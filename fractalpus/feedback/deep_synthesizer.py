"""Rich ``--depth deep`` feedback report synthesizer.

Pure Python stdlib telemetry synthesizer that turns raw ``.ops/`` scars,
friction/autopilot logs, and ``degraded_organs.jsonl`` into ranked root-cause
families, CLI/hook/Windows ergonomics breakdowns, live-vs-stale degraded-organ
drilldowns, and prioritized P0/P1/P2 high-ROI recommendations.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.feedback.telemetry_schema_normalizer import (
    classify_friction_category,
    classify_rsi_event_type,
    count_valid_shift_handoffs,
    normalize_rotation_journal_entry,
    normalize_tool_telemetry_status,
)

_FORBIDDEN_FILENAMES = frozenset({".env", "id_rsa", "id_ed25519", "credentials.json"})
_FORBIDDEN_EXTENSIONS = frozenset({".pem", ".key", ".p12", ".pfx", ".secret"})
_LIVE_WINDOW_HOURS = 72
_RECOVERED_STATES = frozenset({"healthy", "recovered", "ok", "resolved", "up", "active", "green"})

_SCAR_FAMILY_RULES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "plugin_lock_contention",
        ("lock", "contention", "flock", "mutex", "sqlite", "busy", "plugin lock", "database is locked"),
        "Add bounded lock backoff with jitter and release file/DB locks before spawning child processes.",
    ),
    (
        "hook_guard_denials",
        ("hook", "guard", "denied", "denial", "blocked", "preinvocation", "l1-exec", "topology guard"),
        "Surface actionable remediation hints in guard denials and align pre-flight checks with active role topology.",
    ),
    (
        "canary_timeouts",
        ("canary", "timeout", "timed out", "stripped_path_canary", "deadline", "hung", "stall"),
        "Add bounded retry with exponential backoff and emit structured timeout diagnostics on canary probes.",
    ),
    (
        "done_board_drift",
        ("done.json", "board", "drift", "gh_issue_updated", "in-review", "issue sync", "sub-issue"),
        "Automate board-state transition and DONE.json validation in a single atomic closeout step.",
    ),
    (
        "cli_windows_ergonomics",
        ("windows", "powershell", "pwsh", "quoting", "crlf", "cp1252", "encoding", "worktree", "cmd.exe"),
        "Standardize PowerShell 5.1-safe quoting, UTF-8 encoding, and Windows worktree cleanup helpers.",
    ),
)

_DEFAULT_OTHER_FIX = (
    "Triage recurring failure signatures into a deterministic pre-flight gate or regression test."
)

_ERGONOMICS_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "hook_guard_denials",
        "Hook & guard denials",
        ("hook", "guard", "denied", "denial", "blocked", "preinvocation", "l1-exec"),
    ),
    (
        "powershell_quoting",
        "PowerShell quoting & shell syntax",
        ("powershell", "pwsh", "quoting", "quote", "&&", "ps 5.1", "cmd.exe", "cp1252"),
    ),
    (
        "path_canary_latency",
        "PATH & canary latency/timeouts",
        ("canary", "latency", "timeout", "timed out", "stripped_path", "slow"),
    ),
    (
        "lock_contention",
        "File & plugin lock contention",
        ("lock", "contention", "busy", "flock", "mutex", "locked"),
    ),
    (
        "worktree_hygiene",
        "Worktree & branch hygiene",
        ("worktree", "dirty", "prune", "stale branch", "detached"),
    ),
)


def _is_forbidden_path(path: Path) -> bool:
    name_low = path.name.lower()
    if name_low in _FORBIDDEN_FILENAMES or name_low.startswith(".env."):
        return True
    return path.suffix.lower() in _FORBIDDEN_EXTENSIONS


def _safe_read_text(path: Path) -> str | None:
    if not path.is_file() or _is_forbidden_path(path):
        return None
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _safe_read_jsonl(path: Path) -> list[dict[str, Any]]:
    raw = _safe_read_text(path)
    if not raw:
        return []
    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            rows.append({"message": stripped})
            continue
        if isinstance(obj, dict):
            rows.append(obj)
        else:
            rows.append({"message": str(obj)})
    return rows


def _extract_occurrences(item: Any) -> int:
    if isinstance(item, dict):
        for key in ("occurrences", "frequency", "count", "hits", "recurrence_count"):
            val = item.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                return val
            if isinstance(val, float) and val >= 1:
                return int(val)
    return 1


def _extract_scar_text(item: Any) -> tuple[str, str]:
    if isinstance(item, str):
        clean = item.strip()
        return clean[:140], clean.lower()
    if isinstance(item, dict):
        parts: list[str] = []
        summary = ""
        for key in ("title", "name", "summary", "scar", "root_cause", "family", "category", "message", "slug", "id"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                text = val.strip()
                if not summary:
                    summary = text[:140]
                parts.append(text)
        combined = " ".join(parts)
        return (summary or "unnamed scar"), combined.lower()
    return "unnamed scar", ""


def _classify_scar_family(text_lower: str, explicit_family: str | None = None) -> tuple[str, str]:
    if explicit_family:
        norm = explicit_family.strip().lower().replace("-", "_").replace(" ", "_")
        for family, _keywords, fix in _SCAR_FAMILY_RULES:
            if norm == family:
                return family, fix
    for family, keywords, fix in _SCAR_FAMILY_RULES:
        if any(kw in text_lower for kw in keywords):
            return family, fix
    return "other", _DEFAULT_OTHER_FIX


def _collect_graveyard_records(ops_dir: Path) -> list[Any]:
    records: list[Any] = []
    json_sources = (
        ops_dir / "graveyard_scars_index.json",
        ops_dir / "rsi" / "graveyard_scars_index.json",
    )
    for src in json_sources:
        raw = _safe_read_text(src)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, list):
            records.extend(data)
        elif isinstance(data, dict):
            extracted = False
            for key in ("scars", "items", "entries", "triaged", "records", "graveyard"):
                val = data.get(key)
                if isinstance(val, list):
                    records.extend(val)
                    extracted = True
                    break
            if not extracted:
                for key, val in data.items():
                    if isinstance(val, dict):
                        merged = dict(val)
                        merged.setdefault("id", str(key))
                        records.append(merged)
                    elif isinstance(val, str):
                        records.append({"id": str(key), "summary": val})

    for jsonl_src in (
        ops_dir / "graveyard.jsonl",
        ops_dir / "rsi" / "graveyard.jsonl",
    ):
        if jsonl_src.is_file() and not _is_forbidden_path(jsonl_src):
            records.extend(_safe_read_jsonl(jsonl_src))

    return records


def _collect_scar_records(ops_dir: Path) -> list[Any]:
    records: list[Any] = []
    json_sources = (
        ops_dir / "rsi" / "scars_triaged_latest.json",
        ops_dir / "scars_triaged_latest.json",
        ops_dir / "scars.json",
    )
    for src in json_sources:
        raw = _safe_read_text(src)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, list):
            records.extend(data)
        elif isinstance(data, dict):
            extracted = False
            for key in ("scars", "items", "entries", "triaged", "records"):
                val = data.get(key)
                if isinstance(val, list):
                    records.extend(val)
                    extracted = True
                    break
            if not extracted:
                for key, val in data.items():
                    if isinstance(val, dict):
                        merged = dict(val)
                        merged.setdefault("id", str(key))
                        records.append(merged)
                    elif isinstance(val, str):
                        records.append({"id": str(key), "summary": val})

    scars_jsonl = ops_dir / "scars.jsonl"
    if scars_jsonl.is_file() and not _is_forbidden_path(scars_jsonl):
        records.extend(_safe_read_jsonl(scars_jsonl))

    records.extend(_collect_graveyard_records(ops_dir))

    scars_dir = ops_dir / "scars"
    if scars_dir.is_dir():
        try:
            for path in sorted(scars_dir.iterdir()):
                if not path.is_file() or _is_forbidden_path(path):
                    continue
                content = _safe_read_text(path)
                if not content:
                    continue
                if path.suffix.lower() == ".json":
                    try:
                        parsed = json.loads(content)
                        if isinstance(parsed, list):
                            records.extend(parsed)
                        elif isinstance(parsed, dict):
                            records.append(parsed)
                        continue
                    except (json.JSONDecodeError, ValueError):
                        pass
                first_line = next((ln.strip().lstrip("# ") for ln in content.splitlines() if ln.strip()), path.stem)
                records.append({"id": path.stem, "summary": first_line})
        except OSError:
            pass

    return records


def _synthesize_scar_families(ops_dir: Path) -> tuple[list[dict[str, Any]], int]:
    records = _collect_scar_records(ops_dir)
    if not records:
        return [], 0

    buckets: dict[str, dict[str, Any]] = {}
    for rec in records:
        summary, text_lower = _extract_scar_text(rec)
        explicit_family = rec.get("family") if isinstance(rec, dict) and isinstance(rec.get("family"), str) else None
        family, fix = _classify_scar_family(text_lower, explicit_family=explicit_family)
        occurrences = _extract_occurrences(rec)

        bucket = buckets.get(family)
        if bucket is None:
            bucket = {
                "family": family,
                "occurrences": 0,
                "record_count": 0,
                "suggested_fix": fix,
                "samples": [],
            }
            buckets[family] = bucket

        bucket["occurrences"] += occurrences
        bucket["record_count"] += 1
        if summary and summary not in bucket["samples"] and len(bucket["samples"]) < 3:
            bucket["samples"].append(summary)

    ranked = sorted(
        buckets.values(),
        key=lambda item: (-int(item["occurrences"]), -int(item["record_count"]), str(item["family"])),
    )
    total_occurrences = sum(int(item["occurrences"]) for item in ranked)
    return ranked, total_occurrences


def _synthesize_ergonomics(ops_dir: Path) -> dict[str, Any]:
    paths: set[Path] = set()
    for pattern in ("friction*.jsonl", "autopilot*.jsonl"):
        try:
            for p in ops_dir.glob(pattern):
                if p.is_file() and not _is_forbidden_path(p):
                    paths.add(p.resolve())
        except OSError:
            pass
    autopilot_dir = ops_dir / "autopilot"
    if autopilot_dir.is_dir():
        try:
            for p in autopilot_dir.glob("*.jsonl"):
                if p.is_file() and not _is_forbidden_path(p):
                    paths.add(p.resolve())
        except OSError:
            pass

    for extra_path in (
        ops_dir / "rsi" / "events.jsonl",
        ops_dir / "runtime" / "friction_candidates.jsonl",
    ):
        try:
            if extra_path.is_file() and not _is_forbidden_path(extra_path):
                paths.add(extra_path.resolve())
        except OSError:
            pass

    counts: dict[str, int] = {key: 0 for key, _label, _kws in _ERGONOMICS_RULES}
    counts["other_cli_friction"] = 0
    total_events = 0

    for path in sorted(paths):
        for row in _safe_read_jsonl(path):
            total_events += 1
            inferred_cat = classify_friction_category(row)
            inferred_rsi = classify_rsi_event_type(row)
            blob = " ".join(
                [
                    *(
                        str(row.get(k, ""))
                        for k in ("event", "kind", "type", "category", "hook", "reason", "error", "message", "detail")
                        if row.get(k) is not None
                    ),
                    inferred_cat,
                    inferred_rsi,
                ]
            ).lower()
            matched = False
            for key, _label, keywords in _ERGONOMICS_RULES:
                if any(kw in blob for kw in keywords):
                    counts[key] += 1
                    matched = True
            if not matched:
                counts["other_cli_friction"] += 1

    bullets: list[str] = []
    for key, label, _kws in _ERGONOMICS_RULES:
        if counts[key] > 0:
            bullets.append(f"{label}: {counts[key]} event(s) observed across .ops friction/autopilot logs.")
    if counts["other_cli_friction"] > 0:
        bullets.append(
            f"Other CLI/runtime friction: {counts['other_cli_friction']} event(s) recorded."
        )

    return {
        "total_events_analyzed": total_events,
        "category_counts": counts,
        "bullets": bullets,
    }


_MEMORY_CONE_SUFFIXES = frozenset({".md", ".json", ".jsonl"})
_MEMORY_CONE_MAX_HIGHLIGHTS = 10


def _truncate_single_line(text: str, max_len: int = 120) -> str:
    collapsed = " ".join(str(text).split()).strip()
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 3].rstrip() + "..."


def _extract_memory_cone_summary(path: Path) -> str | None:
    content = _safe_read_text(path)
    if not content:
        return None
    suffix = path.suffix.lower()
    if suffix == ".md":
        for line in content.splitlines():
            clean = line.strip().lstrip("#*- ").strip()
            if clean:
                return _truncate_single_line(clean)
        return path.stem
    if suffix == ".json":
        try:
            data = json.loads(content)
        except (json.JSONDecodeError, ValueError):
            return path.stem
        if isinstance(data, dict):
            for key in ("title", "summary", "name", "topic", "message", "note", "slug", "id"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    return _truncate_single_line(val)
        elif isinstance(data, list) and data:
            first = data[0]
            if isinstance(first, str) and first.strip():
                return _truncate_single_line(first)
            if isinstance(first, dict):
                summary, _ = _extract_scar_text(first)
                if summary and summary != "unnamed scar":
                    return _truncate_single_line(summary)
        return path.stem
    if suffix == ".jsonl":
        rows = _safe_read_jsonl(path)
        for row in rows:
            summary, _ = _extract_scar_text(row)
            if summary and summary != "unnamed scar":
                return _truncate_single_line(summary)
        return path.stem
    return None


def _collect_memory_cone_highlights(ops_dir: Path) -> tuple[list[str], int]:
    cone_dir = ops_dir / "memory_cone"
    if not cone_dir.is_dir():
        return [], 0
    highlights: list[str] = []
    seen_highlights: set[str] = set()
    file_count = 0
    try:
        candidates = sorted(cone_dir.rglob("*"))
    except OSError:
        return [], 0
    for path in candidates:
        if not path.is_file() or _is_forbidden_path(path):
            continue
        if path.suffix.lower() not in _MEMORY_CONE_SUFFIXES:
            continue
        file_count += 1
        if len(highlights) >= _MEMORY_CONE_MAX_HIGHLIGHTS:
            continue
        summary = _extract_memory_cone_summary(path)
        if summary:
            entry = f"{path.name}: {summary}"
            if entry not in seen_highlights:
                seen_highlights.add(entry)
                highlights.append(entry)
    return highlights, file_count


def _parse_iso_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _remediation_hint_for_organ(organ: str, reason: str) -> str:
    combined = f"{organ} {reason}".lower()
    if "lock" in combined or "sqlite" in combined or "busy" in combined:
        return "Clear stale lock holders and verify bounded retry backoff on the organ's state store."
    if "timeout" in combined or "canary" in combined or "latency" in combined:
        return "Inspect probe latency and enable bounded retry with structured timeout telemetry."
    if "auth" in combined or "token" in combined or "401" in combined or "403" in combined:
        return "Re-verify credentials/tokens via `fractalpus doctor` without exposing secrets."
    if "hook" in combined or "guard" in combined:
        return "Audit hook configuration and run `fractalpus doctor` to verify guard alignment."
    return "Run `fractalpus doctor` and inspect recent organ health transitions before re-enabling."


def _synthesize_degraded_organs(ops_dir: Path, *, now: datetime) -> dict[str, Any]:
    path = ops_dir / "degraded_organs.jsonl"
    rows = _safe_read_jsonl(path)
    if not rows:
        return {"live": [], "stale": [], "total_records": 0}

    latest_by_organ: dict[str, dict[str, Any]] = {}
    for idx, row in enumerate(rows):
        organ = str(
            row.get("organ") or row.get("name") or row.get("component") or f"unknown_organ_{idx + 1}"
        ).strip()
        reason = str(
            row.get("reason") or row.get("error") or row.get("message") or "unspecified degradation"
        ).strip()
        status = str(row.get("status") or row.get("state") or "degraded").strip().lower()
        ts_raw = (
            row.get("utc")
            or row.get("timestamp")
            or row.get("last_seen")
            or row.get("updated_at")
            or row.get("recorded_at")
            or row.get("ts")
        )
        parsed_ts = _parse_iso_timestamp(ts_raw)
        existing = latest_by_organ.get(organ)
        if existing is None:
            latest_by_organ[organ] = {
                "organ": organ,
                "reason": reason,
                "status": status,
                "last_seen": str(ts_raw) if ts_raw else "unknown",
                "_dt": parsed_ts,
                "_order": idx,
            }
        else:
            prev_dt: datetime | None = existing["_dt"]
            should_replace = False
            if parsed_ts is not None and prev_dt is not None:
                should_replace = parsed_ts >= prev_dt
            elif parsed_ts is not None and prev_dt is None:
                should_replace = True
            elif parsed_ts is None and prev_dt is None:
                should_replace = idx >= existing["_order"]
            if should_replace:
                latest_by_organ[organ] = {
                    "organ": organ,
                    "reason": reason,
                    "status": status,
                    "last_seen": str(ts_raw) if ts_raw else "unknown",
                    "_dt": parsed_ts,
                    "_order": idx,
                }

    cutoff = now - timedelta(hours=_LIVE_WINDOW_HOURS)
    live: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []

    for entry in sorted(latest_by_organ.values(), key=lambda item: str(item["organ"])):
        dt: datetime | None = entry["_dt"]
        status = str(entry["status"])
        item = {
            "organ": entry["organ"],
            "reason": entry["reason"],
            "status": status,
            "last_seen": entry["last_seen"],
            "remediation_hint": _remediation_hint_for_organ(str(entry["organ"]), str(entry["reason"])),
        }
        is_recovered = status in _RECOVERED_STATES
        is_recent = dt is not None and dt >= cutoff
        if not is_recovered and is_recent:
            live.append(item)
        else:
            stale.append(item)

    return {
        "live": live,
        "stale": stale,
        "total_records": len(rows),
    }


def _synthesize_recommendations(
    scar_families: list[dict[str, Any]],
    ergonomics: dict[str, Any],
    degraded_organs: dict[str, Any],
) -> list[dict[str, Any]]:
    recs: list[dict[str, Any]] = []

    for organ in degraded_organs.get("live", []):
        recs.append(
            {
                "priority": "P0",
                "source": "degraded_organ",
                "target": organ["organ"],
                "recommendation": f"Restore live degraded organ `{organ['organ']}` ({organ['reason']}): {organ['remediation_hint']}",
            }
        )

    for family in scar_families:
        occ = int(family["occurrences"])
        fam_name = str(family["family"])
        if occ >= 5 or fam_name in {"plugin_lock_contention", "hook_guard_denials"}:
            priority = "P0"
        elif occ >= 2:
            priority = "P1"
        else:
            priority = "P2"
        recs.append(
            {
                "priority": priority,
                "source": "scar_family",
                "target": fam_name,
                "recommendation": f"[{fam_name}, {occ} occurrence(s)] {family['suggested_fix']}",
            }
        )

    cat_counts: dict[str, int] = ergonomics.get("category_counts", {})
    for key, label, _kws in _ERGONOMICS_RULES:
        cnt = int(cat_counts.get(key, 0))
        if cnt <= 0:
            continue
        priority = "P1" if cnt >= 3 else "P2"
        recs.append(
            {
                "priority": priority,
                "source": "ergonomics",
                "target": key,
                "recommendation": f"Reduce {label.lower()} ({cnt} event(s)) by adding deterministic pre-flight validation and clearer diagnostics.",
            }
        )

    if degraded_organs.get("stale"):
        recs.append(
            {
                "priority": "P2",
                "source": "degraded_organ_stale",
                "target": "degraded_organs.jsonl",
                "recommendation": (
                    f"Archive or prune {len(degraded_organs['stale'])} stale/recovered degraded-organ "
                    "record(s) to keep live health telemetry crisp."
                ),
            }
        )

    priority_rank = {"P0": 0, "P1": 1, "P2": 2}
    recs.sort(key=lambda item: (priority_rank.get(str(item["priority"]), 9), str(item["target"])))
    return recs


def _synthesize_telemetry_normalization(ops_dir: Path) -> dict[str, Any]:
    """Normalize friction, tool telemetry, RSI events, and rotation journal records."""
    friction_rows = _safe_read_jsonl(ops_dir / "runtime" / "friction_candidates.jsonl")
    friction_categories: dict[str, int] = {}
    for row in friction_rows:
        cat = classify_friction_category(row)
        friction_categories[cat] = friction_categories.get(cat, 0) + 1

    tool_rows: list[dict[str, Any]] = []
    for tool_path in (
        ops_dir / "post_tool_use_telemetry.jsonl",
        ops_dir / "runtime" / "post_tool_use_telemetry.jsonl",
    ):
        tool_rows.extend(_safe_read_jsonl(tool_path))
    tool_status_counts: dict[str, int] = {"ok": 0, "error": 0, "denied": 0}
    for row in tool_rows:
        status = normalize_tool_telemetry_status(row)
        tool_status_counts[status] = tool_status_counts.get(status, 0) + 1

    rsi_rows = _safe_read_jsonl(ops_dir / "rsi" / "events.jsonl")
    rsi_event_types: dict[str, int] = {}
    for row in rsi_rows:
        etype = classify_rsi_event_type(row)
        rsi_event_types[etype] = rsi_event_types.get(etype, 0) + 1

    rotation_rows = _safe_read_jsonl(ops_dir / "bus_inbox" / "_rotation_journal.jsonl")
    normalized_rotations = [normalize_rotation_journal_entry(row) for row in rotation_rows]
    empty_placeholder_count = sum(1 for item in normalized_rotations if item["is_empty_placeholder"])
    shift_handoffs_count = count_valid_shift_handoffs(rotation_rows)

    return {
        "friction_categories": friction_categories,
        "tool_status_counts": tool_status_counts,
        "rsi_event_types": rsi_event_types,
        "rotation_journal": {
            "total_records": len(rotation_rows),
            "valid_handoffs": shift_handoffs_count,
            "empty_placeholders": empty_placeholder_count,
        },
        "shift_handoffs_count": shift_handoffs_count,
    }


def synthesize_deep_feedback(
    repo_root: Path,
    *,
    ops_signals: dict[str, Any] | None = None,
    runtime_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Synthesize deep root-cause, ergonomics, degraded-organ, and priority recommendations."""
    root = Path(repo_root)
    ops_dir = root / ".ops"
    now = datetime.now(timezone.utc)

    empty_source_counts = {
        "graveyard_records": 0,
        "rsi_events": 0,
        "friction_candidates": 0,
        "memory_cone_files": 0,
        "degraded_organs_records": 0,
    }

    if not ops_dir.is_dir():
        return {
            "has_ops_dir": False,
            "total_scar_occurrences": 0,
            "scar_families": [],
            "ergonomics": {
                "total_events_analyzed": 0,
                "category_counts": {key: 0 for key, _label, _kws in _ERGONOMICS_RULES} | {"other_cli_friction": 0},
                "bullets": [],
            },
            "degraded_organs": {"live": [], "stale": [], "total_records": 0},
            "degraded_organs_count": {"live": 0, "historical": 0, "total_organs": 0, "total_records": 0},
            "memory_cone_highlights": [],
            "source_counts": empty_source_counts,
            "shift_handoffs_count": 0,
            "telemetry_normalization": {
                "friction_categories": {},
                "tool_status_counts": {"ok": 0, "error": 0, "denied": 0},
                "rsi_event_types": {},
                "rotation_journal": {
                    "total_records": 0,
                    "valid_handoffs": 0,
                    "empty_placeholders": 0,
                },
                "shift_handoffs_count": 0,
            },
            "recommendations": [],
            "context_summary": {
                "ops_signals_present": ops_signals is not None,
                "runtime_metadata_present": runtime_metadata is not None,
            },
        }

    scar_families, total_scar_occurrences = _synthesize_scar_families(ops_dir)
    ergonomics = _synthesize_ergonomics(ops_dir)
    degraded_organs = _synthesize_degraded_organs(ops_dir, now=now)
    graveyard_records_count = len(_collect_graveyard_records(ops_dir))
    rsi_events_count = len(_safe_read_jsonl(ops_dir / "rsi" / "events.jsonl"))
    friction_candidates_count = len(_safe_read_jsonl(ops_dir / "runtime" / "friction_candidates.jsonl"))
    memory_cone_highlights, memory_cone_files = _collect_memory_cone_highlights(ops_dir)
    degraded_organs_count = {
        "live": len(degraded_organs.get("live", [])),
        "historical": len(degraded_organs.get("stale", [])),
        "total_organs": len(degraded_organs.get("live", [])) + len(degraded_organs.get("stale", [])),
        "total_records": int(degraded_organs.get("total_records", 0)),
    }
    source_counts = {
        "graveyard_records": graveyard_records_count,
        "rsi_events": rsi_events_count,
        "friction_candidates": friction_candidates_count,
        "memory_cone_files": memory_cone_files,
        "degraded_organs_records": int(degraded_organs.get("total_records", 0)),
    }
    telemetry_normalization = _synthesize_telemetry_normalization(ops_dir)
    shift_handoffs_count = int(telemetry_normalization["shift_handoffs_count"])
    recommendations = _synthesize_recommendations(scar_families, ergonomics, degraded_organs)

    return {
        "has_ops_dir": True,
        "total_scar_occurrences": total_scar_occurrences,
        "scar_families": scar_families,
        "ergonomics": ergonomics,
        "degraded_organs": degraded_organs,
        "degraded_organs_count": degraded_organs_count,
        "memory_cone_highlights": memory_cone_highlights,
        "source_counts": source_counts,
        "shift_handoffs_count": shift_handoffs_count,
        "telemetry_normalization": telemetry_normalization,
        "recommendations": recommendations,
        "context_summary": {
            "ops_signals_present": ops_signals is not None,
            "runtime_metadata_present": runtime_metadata is not None,
        },
    }


def suggest_feedback_title(
    synthesis: dict[str, Any] | None,
    *,
    ops_signals: dict[str, Any] | None = None,
    notes: str | None = None,
    focus_areas: list[str] | None = None,
) -> str:
    """Generate a descriptive, finding-grounded feedback title.

    Never returns bare ``"Fractalpus Feedback Draft"``.
    """
    data = synthesis if isinstance(synthesis, dict) else {}

    # 1. Top live degraded organ + short reason
    degraded = data.get("degraded_organs") if isinstance(data.get("degraded_organs"), dict) else {}
    live_organs = degraded.get("live") if isinstance(degraded.get("live"), list) else []
    if live_organs and isinstance(live_organs[0], dict):
        organ = str(live_organs[0].get("organ") or "unknown").strip()
        reason = _truncate_single_line(str(live_organs[0].get("reason") or "degraded"), max_len=48)
        return f"Fractalpus Feedback: Live Degraded Organ {organ} ({reason})"

    # 2. Top scar family (+ count)
    scar_families = data.get("scar_families") if isinstance(data.get("scar_families"), list) else []
    if scar_families and isinstance(scar_families[0], dict):
        fam = str(scar_families[0].get("family") or "scar").strip()
        occ = scar_families[0].get("occurrences", 1)
        try:
            occ_int = int(occ)
        except (TypeError, ValueError):
            occ_int = 1
        noun = "occurrence" if occ_int == 1 else "occurrences"
        return f"Fractalpus Feedback: {fam} ({occ_int} {noun})"

    # 3. Top ergonomics category
    ergonomics = data.get("ergonomics") if isinstance(data.get("ergonomics"), dict) else {}
    cat_counts = ergonomics.get("category_counts") if isinstance(ergonomics.get("category_counts"), dict) else {}
    label_map = {key: label for key, label, _kws in _ERGONOMICS_RULES}
    label_map["other_cli_friction"] = "CLI/runtime friction"
    best_cat: tuple[int, str] | None = None
    for key, val in cat_counts.items():
        try:
            cnt = int(val)
        except (TypeError, ValueError):
            continue
        if cnt > 0:
            candidate = (cnt, str(key))
            if best_cat is None or candidate[0] > best_cat[0]:
                best_cat = candidate
    if best_cat is not None:
        cnt, key = best_cat
        label = label_map.get(key, key)
        noun = "event" if cnt == 1 else "events"
        return f"Fractalpus Feedback: {label} ({cnt} {noun})"

    # 4. Memory cone / RSI / friction summary
    source_counts = data.get("source_counts") if isinstance(data.get("source_counts"), dict) else {}
    mc_highlights = data.get("memory_cone_highlights") if isinstance(data.get("memory_cone_highlights"), list) else []
    signal_parts: list[str] = []
    for k in ("rsi_events", "friction_candidates", "graveyard_records", "memory_cone_files"):
        raw_v = source_counts.get(k, 0)
        try:
            v = int(raw_v)
        except (TypeError, ValueError):
            v = 0
        if v > 0:
            signal_parts.append(f"{k}={v}")
    if signal_parts:
        return f"Fractalpus Feedback: Telemetry Signals ({', '.join(signal_parts)})"
    if mc_highlights:
        snippet = _truncate_single_line(str(mc_highlights[0]), max_len=56)
        return f"Fractalpus Feedback: Memory Cone ({snippet})"

    # 5. Focus areas / notes snippet
    clean_focus = [str(item).strip() for item in (focus_areas or []) if str(item).strip()]
    if clean_focus:
        focus_text = _truncate_single_line(", ".join(clean_focus), max_len=56)
        return f"Fractalpus Feedback: {focus_text}"
    if isinstance(notes, str) and notes.strip():
        note_snippet = _truncate_single_line(notes, max_len=56)
        return f"Fractalpus Feedback: {note_snippet}"

    # 6. Grounded telemetry summary
    ops = ops_signals if isinstance(ops_signals, dict) else {}
    scars = ops.get("scar_count", 0)
    friction = ops.get("friction_events_count", 0)
    degraded_cnt = ops.get("degraded_organs_count", 0)
    return (
        f"Fractalpus Feedback: Telemetry Audit "
        f"(scars={scars}, friction={friction}, degraded={degraded_cnt})"
    )


def render_deep_feedback_markdown(synthesis: dict[str, Any]) -> str:
    """Render a deep synthesis dictionary into structured Markdown."""
    lines: list[str] = ["## Deep Root-Cause & Telemetry Synthesis", ""]

    source_counts = synthesis.get("source_counts") or {}
    if source_counts:
        lines.append("### Telemetry Source Coverage")
        lines.append(
            "- "
            + ", ".join(
                f"**{key}**={source_counts.get(key, 0)}"
                for key in (
                    "graveyard_records",
                    "rsi_events",
                    "friction_candidates",
                    "memory_cone_files",
                    "degraded_organs_records",
                )
            )
        )
        lines.append("")

    lines.append("### Top Recurring Scar Families")
    scar_families = synthesis.get("scar_families") or []
    if not scar_families:
        lines.append("- No active recurring scars detected.")
    else:
        for item in scar_families:
            lines.append(
                f"- **{item['family']}** ({item['occurrences']} occurrence(s), "
                f"{item['record_count']} record(s)): {item['suggested_fix']}"
            )
            for sample in item.get("samples") or []:
                lines.append(f"  - Sample: {sample}")
    lines.append("")

    lines.append("### CLI, Hook & Windows Ergonomics")
    ergonomics = synthesis.get("ergonomics") or {}
    bullets = ergonomics.get("bullets") or []
    if not bullets:
        lines.append("- No CLI, hook, or Windows ergonomics friction events detected.")
    else:
        lines.append(f"- **Events analyzed**: {ergonomics.get('total_events_analyzed', 0)}")
        for bullet in bullets:
            lines.append(f"- {bullet}")
    lines.append("")

    lines.append("### Degraded Organs (Live vs Stale)")
    degraded = synthesis.get("degraded_organs") or {}
    live_organs = degraded.get("live") or []
    stale_organs = degraded.get("stale") or []
    counts = synthesis.get("degraded_organs_count") or {}
    live_cnt = int(counts.get("live", len(live_organs)))
    hist_cnt = int(counts.get("historical", len(stale_organs)))
    total_rec = int(counts.get("total_records", degraded.get("total_records", live_cnt + hist_cnt)))
    if not live_organs and not stale_organs:
        lines.append(f"- No degraded organs recorded (live={live_cnt}, historical={hist_cnt}, total_records={total_rec}).")
    else:
        lines.append(
            f"- **degraded_organs_count**: live={live_cnt}, historical={hist_cnt}, total_records={total_rec}"
        )
        lines.append(f"- **Live degraded organs ({len(live_organs)})**:")
        if live_organs:
            for item in live_organs:
                lines.append(
                    f"  - `{item['organ']}` (status: {item['status']}, last_seen: {item['last_seen']}): "
                    f"{item['reason']} — *Hint*: {item['remediation_hint']}"
                )
        else:
            lines.append("  - None.")
        lines.append(f"- **Stale/historical degraded organs ({len(stale_organs)})**:")
        if stale_organs:
            for item in stale_organs:
                lines.append(
                    f"  - `{item['organ']}` (status: {item['status']}, last_seen: {item['last_seen']}): "
                    f"{item['reason']} — *Hint*: {item['remediation_hint']}"
                )
        else:
            lines.append("  - None.")
    lines.append("")

    memory_cone_highlights = synthesis.get("memory_cone_highlights") or []
    if memory_cone_highlights:
        lines.append("### Memory Cone Highlights")
        for highlight in memory_cone_highlights:
            lines.append(f"- {highlight}")
        lines.append("")

    lines.append("### Prioritized High-ROI Recommendations")
    recommendations = synthesis.get("recommendations") or []
    if not recommendations:
        lines.append("- No active recurring scars detected; no high-ROI remediation actions required.")
    else:
        for rec in recommendations:
            lines.append(f"- **[{rec['priority']}]** {rec['recommendation']}")

    return "\n".join(lines).strip()


__all__ = [
    "render_deep_feedback_markdown",
    "suggest_feedback_title",
    "synthesize_deep_feedback",
]
