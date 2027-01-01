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
import math
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi.wave_roi_regression_breaker import (
    evaluate_wave_roi_regression,
    write_wave_roi_receipt,
)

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
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            ts = float(value)
            if not math.isfinite(ts):
                return None
            # Reject negative epoch timestamps and treat millisecond epochs cleanly.
            if ts < 0.0:
                return None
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
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            try:
                num = float(val)
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(num):
                continue
            return num
    return None


def _extract_bool(entry: Mapping[str, Any], keys: tuple[str, ...]) -> bool | None:
    for key in keys:
        if key in entry and entry[key] is not None:
            val = entry[key]
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)):
                if not math.isfinite(val):
                    continue
                return bool(val)
            if isinstance(val, str):
                low = val.strip().lower()
                if low in ("1", "true", "yes", "ok", "pass", "passed", "success", "succeeded"):
                    return True
                if low in ("0", "false", "no", "fail", "failed", "error", "err"):
                    return False
    return None


_JSONL_TAIL_CACHE: dict[tuple[str, int], tuple[int, int, list[dict[str, Any]]]] = {}
_JSONL_TAIL_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0}


def clear_jsonl_tail_cache() -> None:
    """Clear the incremental JSONL tail cache and reset hit/miss counters."""
    _JSONL_TAIL_CACHE.clear()
    _JSONL_TAIL_CACHE_STATS["hits"] = 0
    _JSONL_TAIL_CACHE_STATS["misses"] = 0


def get_jsonl_tail_cache_stats() -> dict[str, int]:
    """Return current incremental JSONL tail cache hit/miss counters."""
    return {
        "hits": _JSONL_TAIL_CACHE_STATS["hits"],
        "misses": _JSONL_TAIL_CACHE_STATS["misses"],
        "entries": len(_JSONL_TAIL_CACHE),
    }


def digest_scorecard_receipt(
    scorecard: Mapping[str, Any],
    *,
    use_native: bool = True,
) -> dict[str, Any]:
    """Compute a canonical receipt digest via ``receipt_digest_s0`` with explicit fallback."""
    canonical = json.dumps(scorecard, sort_keys=True, separators=(",", ":"), default=str)
    try:
        from fractalpus.merkle_provenance.native_digest_bridge import digest_text

        resp = digest_text(canonical, use_native=use_native)
        used_native = bool(resp.get("used_native", False))
        return {
            "sha256": str(resp.get("sha256", "")),
            "backend": str(resp.get("backend", "python_fallback")),
            "used_native": used_native,
            "fallback_reason": (
                "native_skipped"
                if not use_native
                else (None if used_native else "native_unavailable_or_fallback")
            ),
        }
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as exc:
        import hashlib

        return {
            "sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            "backend": "python_fallback",
            "used_native": False,
            "fallback_reason": f"bridge_error:{type(exc).__name__}",
        }


def _read_jsonl_tail(path: Path, tail_bytes: int = DEFAULT_TAIL_BYTES) -> list[dict[str, Any]]:
    """Read JSONL records from the tail of ``path`` with ``(size, mtime_ns)`` cursor caching.

    When the file exceeds ``tail_bytes``, seek to ``size - tail_bytes`` and skip
    the potentially truncated first line.
    """
    if isinstance(tail_bytes, bool) or not isinstance(tail_bytes, int) or tail_bytes < 0:
        return []
    if not path.is_file():
        return []
    try:
        st = os.stat(path)
    except OSError:
        return []
    cache_key = (str(path), int(tail_bytes))
    cached = _JSONL_TAIL_CACHE.get(cache_key)
    if cached is not None and cached[0] == st.st_size and cached[1] == st.st_mtime_ns:
        _JSONL_TAIL_CACHE_STATS["hits"] += 1
        return list(cached[2])

    _JSONL_TAIL_CACHE_STATS["misses"] += 1
    try:
        with path.open("rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if size == 0:
                _JSONL_TAIL_CACHE[cache_key] = (st.st_size, st.st_mtime_ns, [])
                return []
            if tail_bytes > 0 and size > tail_bytes:
                fh.seek(size - tail_bytes)
                raw = fh.read()
                newline_idx = raw.find(b"\n")
                if newline_idx == -1:
                    _JSONL_TAIL_CACHE[cache_key] = (st.st_size, st.st_mtime_ns, [])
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
    _JSONL_TAIL_CACHE[cache_key] = (st.st_size, st.st_mtime_ns, records)
    return list(records)


def _read_json_file(path: Path) -> Any:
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
    *,
    cap_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ops_dir = repo_root / ".ops"
    cap_path = ops_dir / "capability_ledger.jsonl"
    jev_path = ops_dir / "jev_receipts.jsonl"
    tier_path = ops_dir / "tier_outcomes.jsonl"
    routing_path = ops_dir / "routing_ledger.jsonl"

    if cap_records is None:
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
            if entry_ts is not None and ttl_sec is not None and ttl_sec >= 0.0:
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
    if (
        not isinstance(active_val, bool)
        and not isinstance(total_val, bool)
        and isinstance(active_val, (int, float))
        and isinstance(total_val, (int, float))
        and math.isfinite(active_val)
        and math.isfinite(total_val)
        and active_val >= 0
        and total_val >= 0
    ):
        return min(int(active_val), int(total_val)), int(total_val)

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
                if score is not None and 0.0 <= score <= 1.0:
                    acc_vals.append(score)
            lat = _extract_float(rec, ("latency_ms", "elapsed_ms", "duration_ms", "ms"))
            if lat is not None and lat >= 0.0:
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


def _compute_zero_bounce_roi(
    repo_root: Path,
    tail_bytes: int,
) -> dict[str, Any]:
    """Compute zero-bounce pre-push ROI metrics truthfully from local receipts."""
    path = repo_root / ".ops" / "zero_bounce_receipts.jsonl"
    present = path.is_file()
    records = _read_jsonl_tail(path, tail_bytes)

    total_runs = len(records)
    local_catches = 0
    ci_bounces_avoided = 0
    clean_passes = 0
    ci_bounces = 0
    baseline_rates: list[float] = []
    s0_runs = 0
    s1_runs = 0
    s2_runs = 0

    for rec in records:
        catches = _extract_float(rec, ("local_catches", "caught_before_ci", "pre_push_catches"))
        if catches is not None and catches > 0:
            local_catches += int(catches)

        avoided_flag = _extract_bool(rec, ("ci_bounce_avoided", "bounce_avoided"))
        avoided_count = _extract_float(rec, ("ci_bounces_avoided", "bounces_avoided"))
        if avoided_count is not None and avoided_count > 0:
            ci_bounces_avoided += int(avoided_count)
        elif avoided_flag is True:
            ci_bounces_avoided += 1

        if _extract_bool(rec, ("ci_bounced", "bounced")) is True:
            ci_bounces += 1
        elif _extract_bool(rec, ("passed", "ok", "clean_pass")) is True:
            clean_passes += 1

        base_rate = _extract_float(rec, ("baseline_bounce_rate",))
        if base_rate is not None and 0.0 <= base_rate <= 1.0:
            baseline_rates.append(base_rate)

        tg = rec.get("three_gear_execution")
        if isinstance(tg, Mapping):
            if _extract_bool(tg, ("s0_blood", "s0")) is True or (_extract_float(tg, ("s0_blood", "s0")) or 0) > 0:
                s0_runs += 1
            if _extract_bool(tg, ("s1_jev", "s1")) is True or (_extract_float(tg, ("s1_jev", "s1")) or 0) > 0:
                s1_runs += 1
            if _extract_bool(tg, ("s2_deepseek", "s2")) is True or (_extract_float(tg, ("s2_deepseek", "s2")) or 0) > 0:
                s2_runs += 1

    current_bounce_rate: float | None = None
    baseline_bounce_rate: float | None = None
    compounding_delta: float | None = None
    if total_runs > 0:
        current_bounce_rate = round(ci_bounces / total_runs, 4)
        if baseline_rates:
            baseline_bounce_rate = round(sum(baseline_rates) / len(baseline_rates), 4)
            compounding_delta = round(baseline_bounce_rate - current_bounce_rate, 4)

    return {
        "present": present,
        "sample_count": total_runs,
        "total_runs": total_runs,
        "local_catches": local_catches,
        "ci_bounces_avoided": ci_bounces_avoided,
        "clean_passes": clean_passes,
        "ci_bounces": ci_bounces,
        "current_bounce_rate": current_bounce_rate,
        "baseline_bounce_rate": baseline_bounce_rate,
        "compounding_delta": compounding_delta,
        "three_gear_smartscripts": {
            "engine_model": "3-Gear Cognitive Engine (S0 Blood + S1 Jev 1.16.0 + S2 DeepSeek V4.1-1214)",
            "s0_blood_runs": s0_runs,
            "s1_jev_runs": s1_runs,
            "s2_deepseek_runs": s2_runs,
        },
        "source_path": _rel_path(path, repo_root),
    }


def compute_compounding_scorecard(
    repo_root: Path | str | None = None,
    *,
    now_utc: datetime | None = None,
    tail_bytes: int = DEFAULT_TAIL_BYTES,
    wave_history: Sequence[Mapping[str, Any]] | None = None,
    roi_receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    """Compute the live 4-System Compounding Scorecard & RSI Velocity metrics."""
    t0 = time.perf_counter()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    now = _utc_now(now_utc)

    routing_records = _read_jsonl_tail(root / ".ops" / "routing_ledger.jsonl", tail_bytes)
    cap_records = _read_jsonl_tail(root / ".ops" / "capability_ledger.jsonl", tail_bytes)
    four_system_share = _compute_four_system_share(root, tail_bytes, routing_records, cap_records=cap_records)
    zero_rot = _compute_zero_rot(root, now, tail_bytes)
    organ_activation = _compute_organ_activation(root, tail_bytes)
    smartscripts = _compute_smartscripts(root, now, tail_bytes)
    routing_ledger_samples = _compute_routing_ledger_samples(root, routing_records)
    zero_bounce_roi = _compute_zero_bounce_roi(root, tail_bytes)

    longitudinal = compute_longitudinal_scorecard(
        root,
        now_utc=now,
        tail_bytes=tail_bytes,
        _cap_records=cap_records,
    )
    longitudinal_summary = {
        "cycle_count": longitudinal["cycle_count"],
        "overall_direction": longitudinal["overall_direction"],
        "watchdog_status": longitudinal["watchdog"]["status"],
        "alert_count": longitudinal["watchdog"]["alert_count"],
        "pendulum_count": longitudinal["watchdog"]["pendulum_count"],
        "metrics_summary": {
            metric_name: {
                "direction": metric_data.get("direction"),
                "latest_value": metric_data.get("latest_value"),
                "pct_delta": metric_data.get("pct_delta"),
                "sample_count": metric_data.get("sample_count"),
            }
            for metric_name, metric_data in longitudinal["metrics"].items()
        },
    }

    wave_roi_report = evaluate_wave_roi_regression(
        wave_history if wave_history is not None else []
    )
    if roi_receipt_path is not None:
        write_wave_roi_receipt(wave_roi_report, roi_receipt_path)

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
        "zero_bounce_roi": zero_bounce_roi,
        "longitudinal_rsi": longitudinal_summary,
        "wave_roi_regression_breaker": wave_roi_report.to_dict(),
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

    zb = scorecard.get("zero_bounce_roi", {})
    if isinstance(zb, Mapping):
        tg = zb.get("three_gear_smartscripts", {})
        tg_map = tg if isinstance(tg, Mapping) else {}
        lines.append(
            f"  Zero-Bounce ROI: n={zb.get('sample_count', 0)} "
            f"local_catches={zb.get('local_catches', 0)} "
            f"avoided={zb.get('ci_bounces_avoided', 0)} "
            f"delta={zb.get('compounding_delta')} | "
            f"3-Gear(S0={tg_map.get('s0_blood_runs', 0)}, "
            f"S1_Jev={tg_map.get('s1_jev_runs', 0)}, "
            f"S2_DeepSeek={tg_map.get('s2_deepseek_runs', 0)})"
        )

    lrsi = scorecard.get("longitudinal_rsi", {})
    if isinstance(lrsi, Mapping):
        lines.append(
            f"  Longitudinal RSI: cycles={lrsi.get('cycle_count', 0)} "
            f"direction={lrsi.get('overall_direction', 'insufficient_data')} "
            f"watchdog={lrsi.get('watchdog_status', 'insufficient_data')} "
            f"alerts={lrsi.get('alert_count', 0)} "
            f"pendulums={lrsi.get('pendulum_count', 0)}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Longitudinal RSI Compounding Scorecard & Regression Watchdog (ASI-F2 #5612)
# ---------------------------------------------------------------------------

_REUSE_SAVINGS_FIELDS: tuple[str, ...] = (
    "tokens_saved",
    "wall_ms_saved",
    "usd_saved",
    "reuse_hits",
)

_CORE_METRIC_PREFERENCES: tuple[tuple[str, str], ...] = (
    ("scar_to_gate_turnaround_s", "lower_is_better"),
    ("capability_effectiveness_ratio", "higher_is_better"),
    ("release_latency_s", "lower_is_better"),
    ("smartscript_reuse_savings", "higher_is_better"),
)

_METRIC_RECOMMENDED_ACTIONS: dict[str, str] = {
    "scar_to_gate_turnaround_s": (
        "Audit RSI event-to-gate crystallization bottlenecks and remove manual stalls between scar discovery and gate promotion."
    ),
    "capability_effectiveness_ratio": (
        "Inspect capability ledger misses and prune or recalibrate low-yield capability triggers."
    ),
    "release_latency_s": (
        "Profile release train verification steps and parallelize independent checks to cut cycle latency."
    ),
    "smartscript_reuse_savings": (
        "Review SmartScript matching and depot indexing to restore pack reuse hit rates and savings."
    ),
}

_PENDULUM_RECOMMENDED_ACTIONS: dict[str, str] = {
    "scar_to_gate_turnaround_s": (
        "Stabilize RSI crystallization thresholds with hysteresis to stop turnaround oscillation."
    ),
    "capability_effectiveness_ratio": (
        "Hold capability promotion thresholds steady for a full window and inspect flip-flopping triggers."
    ),
    "release_latency_s": (
        "Identify alternating queue/flake variance in the release train and enforce deterministic timing baselines."
    ),
    "smartscript_reuse_savings": (
        "Stabilize SmartScript pack ranking/eviction rules to eliminate reuse oscillation."
    ),
}


def _normalize_reuse_savings(raw: Any) -> dict[str, float]:
    """Normalize smartscript_reuse_savings into canonical 4-key dict, or {} when absent."""
    if raw is None or isinstance(raw, bool):
        return {}
    if isinstance(raw, (int, float)):
        num = float(raw)
        if not math.isfinite(num) or num < 0.0:
            return {}
        return {
            "tokens_saved": num,
            "wall_ms_saved": 0.0,
            "usd_saved": 0.0,
            "reuse_hits": 0.0,
        }
    if isinstance(raw, Mapping):
        has_any = False
        normalized: dict[str, float] = {}
        for key in _REUSE_SAVINGS_FIELDS:
            val = raw.get(key)
            if val is not None and not isinstance(val, bool) and isinstance(val, (int, float)):
                try:
                    num = float(val)
                except (TypeError, ValueError, OverflowError):
                    normalized[key] = 0.0
                    continue
                if not math.isfinite(num) or num < 0.0:
                    normalized[key] = 0.0
                    continue
                normalized[key] = num
                has_any = True
            else:
                normalized[key] = 0.0
        return normalized if has_any else {}
    return {}


def _reuse_savings_score(savings: Mapping[str, float]) -> float:
    """Monotonic composite score reflecting all four reuse savings fields."""
    return (
        float(savings.get("tokens_saved", 0.0))
        + float(savings.get("wall_ms_saved", 0.0))
        + float(savings.get("usd_saved", 0.0)) * 1000.0
        + float(savings.get("reuse_hits", 0.0)) * 100.0
    )


def _normalize_timestamp_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text if text else None
    dt = _parse_timestamp(value)
    if dt is not None:
        return dt.isoformat()
    return None


@dataclass
class CycleMetricsSnapshot:
    """Single RSI cycle snapshot capturing the 4 core longitudinal metrics."""

    cycle_id: str
    timestamp_utc: str | None = None
    scar_to_gate_turnaround_s: float | None = None
    capability_effectiveness_ratio: float | None = None
    release_latency_s: float | None = None
    smartscript_reuse_savings: dict[str, float] = field(default_factory=dict)
    repo_id: str | None = None
    source_paths: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycle_id": self.cycle_id,
            "timestamp_utc": self.timestamp_utc,
            "scar_to_gate_turnaround_s": self.scar_to_gate_turnaround_s,
            "capability_effectiveness_ratio": self.capability_effectiveness_ratio,
            "release_latency_s": self.release_latency_s,
            "smartscript_reuse_savings": dict(self.smartscript_reuse_savings),
            "repo_id": self.repo_id,
            "source_paths": list(self.source_paths),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> CycleMetricsSnapshot:
        cycle_id_raw = None
        for key in ("cycle_id", "id", "wave", "cycle"):
            val = data.get(key)
            if val is not None and str(val).strip():
                cycle_id_raw = str(val).strip()
                break
        cycle_id = cycle_id_raw or ""

        ts_utc: str | None = None
        for key in ("timestamp_utc", "utc", "ts", "timestamp", "created_at", "recorded_at", "at"):
            if key in data and data.get(key) is not None:
                ts_utc = _normalize_timestamp_str(data.get(key))
                if ts_utc is not None:
                    break

        scar_to_gate = _extract_float(
            data,
            ("scar_to_gate_turnaround_s", "scar_to_gate_s", "turnaround_s"),
        )
        if scar_to_gate is not None and scar_to_gate < 0.0:
            scar_to_gate = None

        cap_ratio = _extract_float(
            data,
            ("capability_effectiveness_ratio", "effectiveness_ratio"),
        )
        if cap_ratio is not None and not (0.0 <= cap_ratio <= 1.0):
            cap_ratio = None
        if cap_ratio is None:
            invoked = _extract_float(data, ("invoked", "invoked_count"))
            effective = _extract_float(data, ("effective", "effective_count"))
            if invoked is not None and invoked > 0.0 and effective is not None and effective >= 0.0:
                cap_ratio = round(min(effective / invoked, 1.0), 6)

        release_latency = _extract_float(
            data,
            ("release_latency_s", "release_cycle_latency_s"),
        )
        if release_latency is not None and release_latency < 0.0:
            release_latency = None

        reuse_savings = _normalize_reuse_savings(data.get("smartscript_reuse_savings"))

        repo_id_val = data.get("repo_id")
        repo_id = str(repo_id_val).strip() if isinstance(repo_id_val, str) and repo_id_val.strip() else None

        src_raw = data.get("source_paths")
        source_paths: list[str] = []
        if isinstance(src_raw, (list, tuple)):
            for item in src_raw:
                if isinstance(item, str) and item.strip():
                    source_paths.append(item.strip())

        meta_raw = data.get("metadata")
        metadata = dict(meta_raw) if isinstance(meta_raw, Mapping) else {}

        return cls(
            cycle_id=cycle_id,
            timestamp_utc=ts_utc,
            scar_to_gate_turnaround_s=scar_to_gate,
            capability_effectiveness_ratio=cap_ratio,
            release_latency_s=release_latency,
            smartscript_reuse_savings=reuse_savings,
            repo_id=repo_id,
            source_paths=source_paths,
            metadata=metadata,
        )


@dataclass
class MetricTrend:
    """Trend summary for a single longitudinal RSI metric."""

    metric: str
    direction_preference: str
    first_value: float | None
    latest_value: float | None
    absolute_delta: float | None
    pct_delta: float | None
    direction: str
    consecutive_degradation_streak: int
    sample_count: int
    series: list[dict[str, Any]]
    breakdown: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "direction_preference": self.direction_preference,
            "first_value": self.first_value,
            "latest_value": self.latest_value,
            "absolute_delta": self.absolute_delta,
            "pct_delta": self.pct_delta,
            "direction": self.direction,
            "consecutive_degradation_streak": self.consecutive_degradation_streak,
            "sample_count": self.sample_count,
            "series": list(self.series),
            "breakdown": dict(self.breakdown),
        }


@dataclass
class RegressionAlert:
    """Alert emitted by the automatic regression / pendulum watchdog."""

    metric: str
    consecutive_cycles: int
    severity: str
    series_tail: list[float]
    delta_total: float
    recommended_action: str
    cycle_ids: list[str]
    kind: str = "consecutive_regression"

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "consecutive_cycles": self.consecutive_cycles,
            "severity": self.severity,
            "series_tail": list(self.series_tail),
            "delta_total": self.delta_total,
            "recommended_action": self.recommended_action,
            "cycle_ids": list(self.cycle_ids),
            "kind": self.kind,
        }


@dataclass
class LongitudinalScorecard:
    """Full longitudinal multi-cycle RSI compounding scorecard."""

    schema_version: str
    generated_utc: str
    repo_root: str
    elapsed_ms: float
    cycle_count: int
    cycles: list[dict[str, Any]]
    metrics: dict[str, dict[str, Any]]
    watchdog: dict[str, Any]
    overall_direction: str
    source_paths: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_utc": self.generated_utc,
            "repo_root": self.repo_root,
            "elapsed_ms": self.elapsed_ms,
            "cycle_count": self.cycle_count,
            "cycles": list(self.cycles),
            "metrics": dict(self.metrics),
            "watchdog": dict(self.watchdog),
            "overall_direction": self.overall_direction,
            "source_paths": list(self.source_paths),
        }


def _coerce_snapshot(item: Mapping[str, Any] | CycleMetricsSnapshot) -> CycleMetricsSnapshot:
    if isinstance(item, CycleMetricsSnapshot):
        return item
    if isinstance(item, Mapping):
        return CycleMetricsSnapshot.from_mapping(item)
    return CycleMetricsSnapshot(cycle_id="")


def _safe_epsilon(value: Any, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    num = float(value)
    if not math.isfinite(num) or num < 0.0:
        return default
    return num


def _derive_cycle_id(rec: Mapping[str, Any], default: str = "default") -> str:
    for key in ("cycle_id", "wave", "cycle", "id"):
        val = rec.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    dt = _extract_entry_ts(rec)
    if dt is not None:
        return dt.strftime("%Y-%m-%d")
    return default


def _append_source_path(snap: CycleMetricsSnapshot, rel: str) -> None:
    if rel and rel not in snap.source_paths:
        snap.source_paths.append(rel)


def load_rsi_cycle_snapshots(
    repo_root: Path | str,
    *,
    tail_bytes: int = DEFAULT_TAIL_BYTES,
    _cap_records: list[dict[str, Any]] | None = None,
) -> list[CycleMetricsSnapshot]:
    """Load and aggregate multi-cycle RSI snapshots from ``.ops/`` ledgers.

    Returns ``[]`` truthfully when no cycle receipts exist.
    """
    root = Path(repo_root)
    ops_dir = root / ".ops"
    try:
        ops_entries = set(os.listdir(ops_dir))
    except OSError:
        return []

    by_id: dict[str, CycleMetricsSnapshot] = {}
    order: list[str] = []

    def _get_or_create(cid: str, ts_utc: str | None = None) -> CycleMetricsSnapshot:
        if cid not in by_id:
            by_id[cid] = CycleMetricsSnapshot(cycle_id=cid, timestamp_utc=ts_utc)
            order.append(cid)
        elif ts_utc and by_id[cid].timestamp_utc is None:
            by_id[cid].timestamp_utc = ts_utc
        return by_id[cid]

    # 1. Primary explicit cycle ledger: .ops/rsi_cycles.jsonl
    if "rsi_cycles.jsonl" in ops_entries:
        cycles_path = ops_dir / "rsi_cycles.jsonl"
        rel_cycles = _rel_path(cycles_path, root)
        for idx, rec in enumerate(_read_jsonl_tail(cycles_path, tail_bytes)):
            snap = CycleMetricsSnapshot.from_mapping(rec)
            if not snap.cycle_id:
                snap.cycle_id = _derive_cycle_id(rec, default=f"cycle_{idx}")
            _append_source_path(snap, rel_cycles)
            if snap.cycle_id in by_id:
                existing = by_id[snap.cycle_id]
                if snap.timestamp_utc is not None:
                    existing.timestamp_utc = snap.timestamp_utc
                if snap.scar_to_gate_turnaround_s is not None:
                    existing.scar_to_gate_turnaround_s = snap.scar_to_gate_turnaround_s
                if snap.capability_effectiveness_ratio is not None:
                    existing.capability_effectiveness_ratio = snap.capability_effectiveness_ratio
                if snap.release_latency_s is not None:
                    existing.release_latency_s = snap.release_latency_s
                if snap.smartscript_reuse_savings:
                    existing.smartscript_reuse_savings = dict(snap.smartscript_reuse_savings)
                if snap.repo_id is not None:
                    existing.repo_id = snap.repo_id
                for sp in snap.source_paths:
                    _append_source_path(existing, sp)
                if snap.metadata:
                    existing.metadata.update(snap.metadata)
            else:
                by_id[snap.cycle_id] = snap
                order.append(snap.cycle_id)

    # 2. Scar-to-gate turnaround from .ops/rsi_events.jsonl & .ops/rsi_loop_state.json
    scar_samples: dict[str, list[float]] = {}
    if "rsi_events.jsonl" in ops_entries:
        rsi_events_path = ops_dir / "rsi_events.jsonl"
        rel_events = _rel_path(rsi_events_path, root)
        scar_seen: dict[str, tuple[str, datetime]] = {}
        for rec in _read_jsonl_tail(rsi_events_path, tail_bytes):
            cid = _derive_cycle_id(rec)
            ts = _extract_entry_ts(rec)
            direct_turnaround = _extract_float(
                rec,
                ("scar_to_gate_turnaround_s", "scar_to_gate_s", "turnaround_s"),
            )
            if direct_turnaround is not None:
                scar_samples.setdefault(cid, []).append(direct_turnaround)
                _append_source_path(_get_or_create(cid, ts.isoformat() if ts else None), rel_events)
                continue

            scar_id = rec.get("scar_id") or rec.get("fingerprint") or rec.get("issue_id")
            event_type = str(rec.get("event") or rec.get("type") or rec.get("kind") or "").strip().lower()
            if isinstance(scar_id, str) and scar_id.strip() and ts is not None:
                key = scar_id.strip()
                if any(tok in event_type for tok in ("scar", "discover", "detect", "open")):
                    scar_seen.setdefault(key, (cid, ts))
                elif key in scar_seen and any(
                    tok in event_type for tok in ("gate", "crystalliz", "smartscript", "promot", "graduat")
                ):
                    start_cid, start_ts = scar_seen.pop(key)
                    delta_s = (ts - start_ts).total_seconds()
                    if delta_s >= 0.0:
                        target_cid = cid or start_cid
                        scar_samples.setdefault(target_cid, []).append(delta_s)
                        _append_source_path(_get_or_create(target_cid, ts.isoformat()), rel_events)

    if "rsi_loop_state.json" in ops_entries:
        rsi_state_path = ops_dir / "rsi_loop_state.json"
        state_obj = _read_json_file(rsi_state_path)
        if isinstance(state_obj, Mapping):
            rel_state = _rel_path(rsi_state_path, root)
            direct = _extract_float(
                state_obj,
                ("scar_to_gate_turnaround_s", "scar_to_gate_s", "turnaround_s"),
            )
            if direct is not None:
                cid = _derive_cycle_id(state_obj)
                ts = _extract_entry_ts(state_obj)
                scar_samples.setdefault(cid, []).append(direct)
                _append_source_path(_get_or_create(cid, ts.isoformat() if ts else None), rel_state)

    for cid, vals in scar_samples.items():
        snap = _get_or_create(cid)
        if snap.scar_to_gate_turnaround_s is None and vals:
            snap.scar_to_gate_turnaround_s = round(sum(vals) / len(vals), 4)

    # 3. Capability effectiveness ratio from .ops/capability_ledger.jsonl
    if _cap_records is not None or "capability_ledger.jsonl" in ops_entries:
        cap_path = ops_dir / "capability_ledger.jsonl"
        rel_cap = _rel_path(cap_path, root)
        cap_agg: dict[str, list[float]] = {}
        cap_ratios: dict[str, list[float]] = {}
        cap_source = _cap_records if _cap_records is not None else _read_jsonl_tail(cap_path, tail_bytes)
        for rec in cap_source:
            cid = _derive_cycle_id(rec)
            ts = _extract_entry_ts(rec)
            explicit_ratio = _extract_float(
                rec,
                ("capability_effectiveness_ratio", "effectiveness_ratio"),
            )
            if explicit_ratio is not None:
                cap_ratios.setdefault(cid, []).append(explicit_ratio)
                _append_source_path(_get_or_create(cid, ts.isoformat() if ts else None), rel_cap)
                continue

            invoked = _extract_float(rec, ("invoked", "invoked_count"))
            effective = _extract_float(rec, ("effective", "effective_count"))
            if invoked is not None and invoked > 0.0 and effective is not None:
                totals = cap_agg.setdefault(cid, [0.0, 0.0])
                totals[0] += effective
                totals[1] += invoked
                _append_source_path(_get_or_create(cid, ts.isoformat() if ts else None), rel_cap)
                continue

            ok = _extract_bool(rec, ("effective", "success", "ok", "passed", "hit"))
            if ok is not None:
                totals = cap_agg.setdefault(cid, [0.0, 0.0])
                totals[0] += 1.0 if ok else 0.0
                totals[1] += 1.0
                _append_source_path(_get_or_create(cid, ts.isoformat() if ts else None), rel_cap)

        for cid in set(cap_ratios) | set(cap_agg):
            snap = _get_or_create(cid)
            if snap.capability_effectiveness_ratio is not None:
                continue
            if cap_ratios.get(cid):
                snap.capability_effectiveness_ratio = round(
                    sum(cap_ratios[cid]) / len(cap_ratios[cid]), 6
                )
            elif cid in cap_agg and cap_agg[cid][1] > 0.0:
                snap.capability_effectiveness_ratio = round(
                    cap_agg[cid][0] / cap_agg[cid][1], 6
                )

    # 4. Release cycle latency from .ops/release_receipts.jsonl & .ops/release_train_history.jsonl
    for rel_name in ("release_receipts.jsonl", "release_train_history.jsonl"):
        if rel_name not in ops_entries:
            continue
        rpath = ops_dir / rel_name
        rel_r = _rel_path(rpath, root)
        rel_lat_samples: dict[str, list[float]] = {}
        for rec in _read_jsonl_tail(rpath, tail_bytes):
            lat = _extract_float(
                rec,
                ("release_latency_s", "release_cycle_latency_s", "duration_s", "elapsed_s"),
            )
            if lat is None:
                lat_ms = _extract_float(rec, ("duration_ms", "elapsed_ms", "latency_ms"))
                if lat_ms is not None:
                    lat = lat_ms / 1000.0
            if lat is None:
                continue
            cid = _derive_cycle_id(rec)
            ts = _extract_entry_ts(rec)
            rel_lat_samples.setdefault(cid, []).append(lat)
            _append_source_path(_get_or_create(cid, ts.isoformat() if ts else None), rel_r)

        for cid, vals in rel_lat_samples.items():
            snap = _get_or_create(cid)
            if snap.release_latency_s is None and vals:
                snap.release_latency_s = round(sum(vals) / len(vals), 4)

    # 5. SmartScript reuse savings from .ops/smartscript_reuse.jsonl & .ops/federation_transfer_receipts.jsonl
    for ss_name in ("smartscript_reuse.jsonl", "federation_transfer_receipts.jsonl"):
        if ss_name not in ops_entries:
            continue
        spath = ops_dir / ss_name
        rel_s = _rel_path(spath, root)
        savings_agg: dict[str, dict[str, float]] = {}
        for rec in _read_jsonl_tail(spath, tail_bytes):
            raw_nested = rec.get("smartscript_reuse_savings")
            rec_savings = _normalize_reuse_savings(raw_nested) if raw_nested is not None else _normalize_reuse_savings(rec)
            if not rec_savings:
                continue
            cid = _derive_cycle_id(rec)
            ts = _extract_entry_ts(rec)
            bucket = savings_agg.setdefault(
                cid,
                {k: 0.0 for k in _REUSE_SAVINGS_FIELDS},
            )
            for key in _REUSE_SAVINGS_FIELDS:
                bucket[key] += rec_savings.get(key, 0.0)
            _append_source_path(_get_or_create(cid, ts.isoformat() if ts else None), rel_s)

        for cid, bucket in savings_agg.items():
            snap = _get_or_create(cid)
            if not snap.smartscript_reuse_savings:
                snap.smartscript_reuse_savings = {k: round(v, 6) for k, v in bucket.items()}

    return [by_id[cid] for cid in order]


def record_cycle_snapshot(
    repo_root: Path | str,
    snapshot: Mapping[str, Any] | CycleMetricsSnapshot,
) -> Path:
    """Atomically append a single cycle snapshot JSON line to ``.ops/rsi_cycles.jsonl``."""
    root = Path(repo_root)
    ops_dir = root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    path = ops_dir / "rsi_cycles.jsonl"
    snap = _coerce_snapshot(snapshot)
    payload = (json.dumps(snap.to_dict(), sort_keys=False, allow_nan=False) + "\n").encode("utf-8")
    with path.open("ab") as fh:
        fh.write(payload)
        fh.flush()
    return path


def _delta_threshold(prev_val: float, curr_val: float, relative_epsilon: float, absolute_epsilon: float) -> float:
    return max(absolute_epsilon, relative_epsilon * max(abs(prev_val), abs(curr_val)))


def _transition_sign(
    prev_val: float,
    curr_val: float,
    relative_epsilon: float,
    absolute_epsilon: float,
) -> int:
    delta = curr_val - prev_val
    thresh = _delta_threshold(prev_val, curr_val, relative_epsilon, absolute_epsilon)
    if abs(delta) <= thresh:
        return 0
    return 1 if delta > 0.0 else -1


def _is_degrading_transition(
    prev_val: float,
    curr_val: float,
    direction_preference: str,
    relative_epsilon: float,
    absolute_epsilon: float,
) -> bool:
    sign = _transition_sign(prev_val, curr_val, relative_epsilon, absolute_epsilon)
    if direction_preference == "lower_is_better":
        return sign > 0
    return sign < 0


def _compute_single_series_trend(
    metric: str,
    direction_preference: str,
    series: list[dict[str, Any]],
    *,
    relative_epsilon: float = 1e-6,
    absolute_epsilon: float = 0.0,
    breakdown: dict[str, Any] | None = None,
) -> MetricTrend:
    sample_count = len(series)
    if sample_count == 0:
        return MetricTrend(
            metric=metric,
            direction_preference=direction_preference,
            first_value=None,
            latest_value=None,
            absolute_delta=None,
            pct_delta=None,
            direction="insufficient_data",
            consecutive_degradation_streak=0,
            sample_count=0,
            series=[],
            breakdown=breakdown or {},
        )

    values = [float(pt["value"]) for pt in series]
    first_val = values[0]
    latest_val = values[-1]
    if sample_count == 1:
        return MetricTrend(
            metric=metric,
            direction_preference=direction_preference,
            first_value=round(first_val, 6),
            latest_value=round(latest_val, 6),
            absolute_delta=None,
            pct_delta=None,
            direction="insufficient_data",
            consecutive_degradation_streak=0,
            sample_count=1,
            series=series,
            breakdown=breakdown or {},
        )

    abs_delta = round(latest_val - first_val, 6)
    if first_val == 0.0:
        pct_delta: float | None = 0.0 if latest_val == 0.0 else None
    else:
        pct_delta = round(((latest_val - first_val) / abs(first_val)) * 100.0, 4)

    sign = _transition_sign(first_val, latest_val, relative_epsilon, absolute_epsilon)
    if sign == 0:
        direction = "stable"
    elif (direction_preference == "lower_is_better" and sign < 0) or (
        direction_preference == "higher_is_better" and sign > 0
    ):
        direction = "improving"
    else:
        direction = "regressing"

    streak = 0
    for idx in range(len(values) - 1, 0, -1):
        if _is_degrading_transition(
            values[idx - 1],
            values[idx],
            direction_preference,
            relative_epsilon,
            absolute_epsilon,
        ):
            streak += 1
        else:
            break

    return MetricTrend(
        metric=metric,
        direction_preference=direction_preference,
        first_value=round(first_val, 6),
        latest_value=round(latest_val, 6),
        absolute_delta=abs_delta,
        pct_delta=pct_delta,
        direction=direction,
        consecutive_degradation_streak=streak,
        sample_count=sample_count,
        series=series,
        breakdown=breakdown or {},
    )


def _extract_metric_series(
    snapshots: Sequence[CycleMetricsSnapshot],
    metric: str,
) -> list[dict[str, Any]]:
    series: list[dict[str, Any]] = []
    for snap in snapshots:
        val: float | None
        if metric == "scar_to_gate_turnaround_s":
            val = snap.scar_to_gate_turnaround_s
        elif metric == "capability_effectiveness_ratio":
            val = snap.capability_effectiveness_ratio
        elif metric == "release_latency_s":
            val = snap.release_latency_s
        elif metric == "smartscript_reuse_savings":
            val = _reuse_savings_score(snap.smartscript_reuse_savings) if snap.smartscript_reuse_savings else None
        else:
            val = None
        if val is not None and not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val):
            series.append({"cycle_id": snap.cycle_id, "value": float(val)})
    return series


def _extract_reuse_field_series(
    snapshots: Sequence[CycleMetricsSnapshot],
    field_name: str,
) -> list[dict[str, Any]]:
    series: list[dict[str, Any]] = []
    for snap in snapshots:
        if snap.smartscript_reuse_savings and field_name in snap.smartscript_reuse_savings:
            val = snap.smartscript_reuse_savings[field_name]
            if not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val):
                series.append(
                    {
                        "cycle_id": snap.cycle_id,
                        "value": float(val),
                    }
                )
    return series


def evaluate_regression_watchdog(
    cycles: Sequence[Mapping[str, Any] | CycleMetricsSnapshot],
    *,
    min_consecutive_cycles: int = 2,
    relative_epsilon: float = 1e-6,
    absolute_epsilon: float = 0.0,
) -> dict[str, Any]:
    """Evaluate consecutive-cycle regression and pendulum oscillation alerts."""
    if isinstance(min_consecutive_cycles, bool) or not isinstance(min_consecutive_cycles, int) or min_consecutive_cycles < 1:
        min_consecutive_cycles = 1
    rel_eps = _safe_epsilon(relative_epsilon, 1e-6)
    abs_eps = _safe_epsilon(absolute_epsilon, 0.0)
    if not isinstance(cycles, Sequence) or isinstance(cycles, (str, bytes)):
        snapshots: list[CycleMetricsSnapshot] = []
    else:
        snapshots = [
            _coerce_snapshot(c)
            for c in cycles
            if isinstance(c, (CycleMetricsSnapshot, Mapping))
        ]
    alerts: list[RegressionAlert] = []
    pendulum_alerts: list[RegressionAlert] = []
    checked_metrics: list[str] = []
    any_sufficient = False

    for metric, pref in _CORE_METRIC_PREFERENCES:
        checked_metrics.append(metric)
        series = _extract_metric_series(snapshots, metric)
        if len(series) < 2:
            continue
        any_sufficient = True
        values = [float(pt["value"]) for pt in series]
        cids = [str(pt["cycle_id"]) for pt in series]

        # 1. Trailing consecutive degradation transitions
        streak = 0
        for idx in range(len(values) - 1, 0, -1):
            if _is_degrading_transition(
                values[idx - 1],
                values[idx],
                pref,
                rel_eps,
                abs_eps,
            ):
                streak += 1
            else:
                break

        if streak >= min_consecutive_cycles:
            tail_vals = [round(v, 6) for v in values[-(streak + 1) :]]
            tail_cids = cids[-(streak + 1) :]
            delta_total = round(values[-1] - values[-(streak + 1)], 6)
            severity = "critical" if streak >= max(min_consecutive_cycles + 1, 3) else "warning"
            alerts.append(
                RegressionAlert(
                    metric=metric,
                    consecutive_cycles=streak,
                    severity=severity,
                    series_tail=tail_vals,
                    delta_total=delta_total,
                    recommended_action=_METRIC_RECOMMENDED_ACTIONS.get(
                        metric,
                        f"Investigate consecutive regressions in {metric}.",
                    ),
                    cycle_ids=tail_cids,
                    kind="consecutive_regression",
                )
            )

        # 2. Pendulum / oscillation detection (>= 3 alternating significant transitions)
        signs: list[int] = [
            _transition_sign(values[i - 1], values[i], rel_eps, abs_eps)
            for i in range(1, len(values))
        ]
        # Build trailing run of strictly alternating non-zero signs
        alt_len = 0
        if signs and signs[-1] != 0:
            alt_len = 1
            for idx in range(len(signs) - 2, -1, -1):
                if signs[idx] != 0 and signs[idx] == -signs[idx + 1]:
                    alt_len += 1
                else:
                    break

        if alt_len >= 3:
            seg_vals = values[-(alt_len + 1) :]
            seg_cids = cids[-(alt_len + 1) :]
            total_variation = sum(abs(seg_vals[i] - seg_vals[i - 1]) for i in range(1, len(seg_vals)))
            net_progress = abs(seg_vals[-1] - seg_vals[0])
            if total_variation > 0.0 and net_progress <= 0.25 * total_variation:
                pendulum_alerts.append(
                    RegressionAlert(
                        metric=metric,
                        consecutive_cycles=alt_len,
                        severity="warning",
                        series_tail=[round(v, 6) for v in seg_vals],
                        delta_total=round(seg_vals[-1] - seg_vals[0], 6),
                        recommended_action=_PENDULUM_RECOMMENDED_ACTIONS.get(
                            metric,
                            f"Stabilize oscillating control signals for {metric}.",
                        ),
                        cycle_ids=seg_cids,
                        kind="pendulum_oscillation",
                    )
                )

    if alerts:
        status = "regression_detected"
    elif pendulum_alerts:
        status = "pendulum_detected"
    elif not any_sufficient:
        status = "insufficient_data"
    else:
        status = "healthy"

    return {
        "status": status,
        "min_consecutive_cycles": min_consecutive_cycles,
        "alerts": [a.to_dict() for a in alerts],
        "pendulum_alerts": [p.to_dict() for p in pendulum_alerts],
        "alert_count": len(alerts),
        "pendulum_count": len(pendulum_alerts),
        "checked_metrics": checked_metrics,
    }


def compute_longitudinal_scorecard(
    repo_root: Path | str | None = None,
    *,
    cycles: Sequence[Mapping[str, Any] | CycleMetricsSnapshot] | None = None,
    min_consecutive_cycles: int = 2,
    relative_epsilon: float = 1e-6,
    absolute_epsilon: float = 0.0,
    now_utc: datetime | None = None,
    tail_bytes: int = DEFAULT_TAIL_BYTES,
    _cap_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute the multi-cycle Longitudinal RSI Compounding Scorecard."""
    t0 = time.perf_counter()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    now = _utc_now(now_utc)

    if cycles is not None:
        if not isinstance(cycles, Sequence) or isinstance(cycles, (str, bytes)):
            snapshots = []
        else:
            snapshots = [
                _coerce_snapshot(c)
                for c in cycles
                if isinstance(c, (CycleMetricsSnapshot, Mapping))
            ]
    else:
        snapshots = load_rsi_cycle_snapshots(root, tail_bytes=tail_bytes, _cap_records=_cap_records)

    metrics_out: dict[str, dict[str, Any]] = {}
    directions: list[str] = []
    source_paths: list[str] = []

    for snap in snapshots:
        for sp in snap.source_paths:
            if sp not in source_paths:
                source_paths.append(sp)

    for metric, pref in _CORE_METRIC_PREFERENCES:
        series = _extract_metric_series(snapshots, metric)
        breakdown: dict[str, Any] = {}
        if metric == "smartscript_reuse_savings":
            for fname in _REUSE_SAVINGS_FIELDS:
                fseries = _extract_reuse_field_series(snapshots, fname)
                ftrend = _compute_single_series_trend(
                    fname,
                    "higher_is_better",
                    fseries,
                    relative_epsilon=relative_epsilon,
                    absolute_epsilon=absolute_epsilon,
                )
                breakdown[fname] = ftrend.to_dict()

        trend = _compute_single_series_trend(
            metric,
            pref,
            series,
            relative_epsilon=relative_epsilon,
            absolute_epsilon=absolute_epsilon,
            breakdown=breakdown,
        )
        metrics_out[metric] = trend.to_dict()
        if trend.direction != "insufficient_data":
            directions.append(trend.direction)

    watchdog = evaluate_regression_watchdog(
        snapshots,
        min_consecutive_cycles=min_consecutive_cycles,
        relative_epsilon=relative_epsilon,
        absolute_epsilon=absolute_epsilon,
    )

    if not directions:
        overall_direction = "insufficient_data"
    else:
        dir_set = set(directions)
        if "improving" in dir_set and "regressing" in dir_set:
            overall_direction = "mixed"
        elif "regressing" in dir_set:
            overall_direction = "regressing"
        elif "improving" in dir_set:
            overall_direction = "improving"
        else:
            overall_direction = "stable"

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    card = LongitudinalScorecard(
        schema_version=SCHEMA_VERSION,
        generated_utc=now.isoformat(),
        repo_root=str(root),
        elapsed_ms=elapsed_ms,
        cycle_count=len(snapshots),
        cycles=[s.to_dict() for s in snapshots],
        metrics=metrics_out,
        watchdog=watchdog,
        overall_direction=overall_direction,
        source_paths=source_paths,
    )
    return card.to_dict()


def format_longitudinal_scorecard(scorecard: Mapping[str, Any]) -> str:
    """Format a longitudinal RSI scorecard dict as concise human-readable text."""
    lines: list[str] = []
    schema = scorecard.get("schema_version", SCHEMA_VERSION)
    elapsed_ms = scorecard.get("elapsed_ms", 0.0)
    cycle_count = scorecard.get("cycle_count", 0)
    overall = scorecard.get("overall_direction", "insufficient_data")
    watchdog = scorecard.get("watchdog", {})
    w_status = watchdog.get("status", "insufficient_data")
    alert_count = watchdog.get("alert_count", 0)
    pendulum_count = watchdog.get("pendulum_count", 0)

    lines.append(
        f"Longitudinal RSI Compounding Scorecard (v{schema}, {elapsed_ms}ms, "
        f"cycles={cycle_count}, overall={overall})"
    )
    lines.append(
        f"  Watchdog: {w_status} | alerts={alert_count} pendulums={pendulum_count}"
    )

    metrics = scorecard.get("metrics", {})
    for metric, _pref in _CORE_METRIC_PREFERENCES:
        data = metrics.get(metric, {})
        direction = data.get("direction", "insufficient_data")
        first_v = data.get("first_value")
        latest_v = data.get("latest_value")
        pct = data.get("pct_delta")
        n = data.get("sample_count", 0)
        streak = data.get("consecutive_degradation_streak", 0)
        pct_str = (
            f"{pct:+.2f}%"
            if not isinstance(pct, bool) and isinstance(pct, (int, float)) and math.isfinite(pct)
            else "n/a"
        )
        lines.append(
            f"  - {metric}: {direction} ({first_v} -> {latest_v}, delta={pct_str}, "
            f"n={n}, deg_streak={streak})"
        )

    for alert in watchdog.get("alerts", []):
        lines.append(
            f"  [ALERT:{alert.get('severity', 'warning').upper()}] {alert.get('metric')}: "
            f"{alert.get('consecutive_cycles')} consecutive regressions "
            f"(delta={alert.get('delta_total')}) -> {alert.get('recommended_action')}"
        )

    for p_alert in watchdog.get("pendulum_alerts", []):
        lines.append(
            f"  [PENDULUM:{p_alert.get('severity', 'warning').upper()}] {p_alert.get('metric')}: "
            f"{p_alert.get('consecutive_cycles')} alternating flips "
            f"-> {p_alert.get('recommended_action')}"
        )

    return "\n".join(lines)
