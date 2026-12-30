"""Live release-over-release compounding scorecard engine.

Reads git release tags, worktree metadata, and bounded ``.ops/`` receipt files
directly from disk with zero ``git`` subprocess calls and zero unbounded
recursive scans.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_HEX_CID_RE = re.compile(r"\b[0-9a-fA-F]{32,}\b")
_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")

_METRIC_KEYS = (
    "autopilot_tick_latency",
    "smartscript_hit_rate",
    "smartscript_zero_token_hit_rate",
    "four_system_cost_roi",
    "worktree_hygiene",
    "organ_activations",
    "live_desktop_proof_pass_rate",
)

_METRIC_LABELS = {
    "autopilot_tick_latency": "Autopilot tick latency",
    "smartscript_hit_rate": "SmartScript $0 hit rate",
    "smartscript_zero_token_hit_rate": "SmartScript zero-token hit rate",
    "four_system_cost_roi": "Four-system cost ROI",
    "worktree_hygiene": "Worktree hygiene",
    "organ_activations": "Organ activations",
    "live_desktop_proof_pass_rate": "Live desktop proof pass rate",
}


def _sanitize_text(value: str) -> str:
    """Strip raw UUIDs and 32+ hex CIDs from human-readable strings."""
    cleaned = _UUID_RE.sub("", value)
    cleaned = _HEX_CID_RE.sub("", cleaned)
    return " ".join(cleaned.split())


def _resolve_git_dirs(repo_root: Path) -> tuple[Path | None, Path | None]:
    """Return ``(git_dir, common_dir)`` without spawning git."""
    dot_git = repo_root / ".git"
    if not dot_git.exists():
        return None, None

    if dot_git.is_dir():
        git_dir = dot_git
    else:
        try:
            content = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return None, None
        if not content.startswith("gitdir:"):
            return None, None
        raw_gitdir = content.split(":", 1)[1].strip()
        git_dir = Path(raw_gitdir)
        if not git_dir.is_absolute():
            git_dir = (repo_root / git_dir).resolve()

    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        try:
            raw_common = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
            common_dir = Path(raw_common)
            if not common_dir.is_absolute():
                common_dir = (git_dir / common_dir).resolve()
        except OSError:
            common_dir = git_dir
    else:
        common_dir = git_dir

    return git_dir, common_dir


def _tag_sort_key(tag: str) -> tuple[int, int, int, int, str]:
    match = _SEMVER_RE.match(tag)
    if match:
        return (1, int(match.group(1)), int(match.group(2)), int(match.group(3)), tag)
    return (0, 0, 0, 0, tag)


def _read_release_tags(common_dir: Path | None) -> dict[str, Any]:
    """Read git tags directly from ``refs/tags`` and ``packed-refs``."""
    tags: set[str] = set()
    if common_dir is not None:
        tags_dir = common_dir / "refs" / "tags"
        if tags_dir.is_dir():
            try:
                for entry in tags_dir.iterdir():
                    if entry.is_file():
                        tags.add(entry.name)
            except OSError:
                pass

        packed_refs = common_dir / "packed-refs"
        if packed_refs.is_file():
            try:
                for line in packed_refs.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith(("#", "^")) or not line.strip():
                        continue
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].startswith("refs/tags/"):
                        tags.add(parts[1][len("refs/tags/") :].split("/", 1)[0])
            except OSError:
                pass

    ordered = sorted(tags, key=_tag_sort_key)
    return {
        "count": len(ordered),
        "latest": ordered[-1] if ordered else None,
        "previous": ordered[-2] if len(ordered) >= 2 else None,
    }


def _read_worktrees(common_dir: Path | None) -> tuple[int, int, bool]:
    """Return ``(active_count, stale_count, inspected)`` from ``<commondir>/worktrees``."""
    if common_dir is None:
        return 0, 0, False
    worktrees_dir = common_dir / "worktrees"
    if not worktrees_dir.is_dir():
        return 0, 0, False

    active = 0
    stale = 0
    try:
        entries = [e for e in worktrees_dir.iterdir() if e.is_dir()]
    except OSError:
        return 0, 0, False

    for entry in entries:
        gitdir_file = entry / "gitdir"
        if not gitdir_file.is_file():
            stale += 1
            continue
        try:
            raw_target = gitdir_file.read_text(encoding="utf-8", errors="ignore").strip()
            target = Path(raw_target)
            if not target.is_absolute():
                target = (entry / target).resolve()
            if target.exists():
                active += 1
            else:
                stale += 1
        except OSError:
            stale += 1

    return active, stale, True


def _load_records_from_dir(ops_dir: Path, subdir: str, limit: int = 25) -> list[dict[str, Any]]:
    """Load bounded JSON/JSONL dict records from ``.ops/<subdir>``."""
    target = ops_dir / subdir
    if not target.is_dir():
        return []

    records: list[dict[str, Any]] = []
    try:
        files = sorted(
            (p for p in target.iterdir() if p.is_file() and p.suffix in {".json", ".jsonl"}),
            key=lambda p: p.stat().st_mtime,
        )
    except OSError:
        return []

    for path in files[-limit:]:
        try:
            if path.stat().st_size > 2_000_000:
                continue
            raw = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        if path.suffix == ".json":
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
            elif isinstance(parsed, list):
                records.extend(item for item in parsed if isinstance(item, dict))
        else:
            for line in raw.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    records.append(parsed)

    return records


def _extract_float(record: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        val = record.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    return None


def _compute_before_after(values: list[float]) -> tuple[float | None, float | None, float | None]:
    if not values:
        return None, None, None
    if len(values) == 1:
        return None, values[0], None
    before = values[0]
    after = values[-1]
    return before, after, round(after - before, 4)


def _metric_autopilot_latency(ops_dir: Path) -> dict[str, Any]:
    records = _load_records_from_dir(ops_dir, "autopilot")
    records.extend(_load_records_from_dir(ops_dir, "telemetry"))
    samples: list[float] = []
    for rec in records:
        val = _extract_float(rec, ("tick_latency_ms", "latency_ms", "elapsed_ms", "duration_ms"))
        if val is not None and val >= 0:
            samples.append(val)

    if not samples:
        return {
            "evidence_level": "unmeasured",
            "current": None,
            "before": None,
            "after": None,
            "delta": None,
            "unit": "ms",
            "samples": 0,
        }

    before, after, delta = _compute_before_after(samples)
    return {
        "evidence_level": "live_verified",
        "current": round(after, 2) if after is not None else None,
        "before": round(before, 2) if before is not None else None,
        "after": round(after, 2) if after is not None else None,
        "delta": round(delta, 2) if delta is not None else None,
        "unit": "ms",
        "samples": len(samples),
    }


def _is_dry_run_receipt(record: dict[str, Any]) -> bool:
    return record.get("dry_run") is True or record.get("execution_mode") == "dry_run"


def _is_smartscript_exec_receipt(record: dict[str, Any]) -> bool:
    has_id = bool(record.get("script_id") or record.get("skill_id"))
    has_exec_field = any(
        key in record
        for key in ("status", "success", "cost_usd", "tokens_used", "native_blood", "elapsed_ms")
    )
    return has_id and has_exec_field


def _is_receipt_success(record: dict[str, Any]) -> bool:
    if "status" in record:
        return str(record.get("status", "")).lower() == "ok"
    if "success" in record:
        return record.get("success") is True
    return False


def _is_zero_token_receipt(record: dict[str, Any]) -> bool:
    tokens_val = _extract_float(record, ("tokens_used",))
    cost_val = _extract_float(record, ("cost_usd",))
    return tokens_val is not None and tokens_val == 0.0 and cost_val is not None and cost_val == 0.0


def _is_zero_cost_or_token_receipt(record: dict[str, Any]) -> bool:
    tokens_val = _extract_float(record, ("tokens_used",))
    cost_val = _extract_float(record, ("cost_usd",))
    return (tokens_val is not None and tokens_val == 0.0) or (
        cost_val is not None and cost_val == 0.0
    )


def _metric_smartscript_hit_rate(ops_dir: Path) -> dict[str, Any]:
    records = _load_records_from_dir(ops_dir, "smartscripts")
    rates: list[float] = []
    exec_hits = 0
    exec_total = 0
    for rec in records:
        if _is_dry_run_receipt(rec):
            continue
        rate = _extract_float(rec, ("hit_rate_pct", "zero_cost_hit_rate_pct", "hit_rate"))
        if rate is not None:
            if 0.0 <= rate <= 1.0 and "hit_rate_pct" not in rec and "zero_cost_hit_rate_pct" not in rec:
                rate *= 100.0
            rates.append(round(rate, 2))
            continue
        hits = _extract_float(rec, ("hits", "zero_cost_hits"))
        total = _extract_float(rec, ("total", "requests", "invocations"))
        if hits is not None and total is not None and total > 0:
            rates.append(round((hits / total) * 100.0, 2))
            continue
        if _is_smartscript_exec_receipt(rec):
            exec_total += 1
            if _is_receipt_success(rec) and _is_zero_cost_or_token_receipt(rec):
                exec_hits += 1
            rates.append(round((exec_hits / exec_total) * 100.0, 2))

    if not rates:
        return {
            "evidence_level": "unmeasured",
            "current": None,
            "before": None,
            "after": None,
            "delta": None,
            "unit": "%",
            "samples": 0,
        }

    before, after, delta = _compute_before_after(rates)
    return {
        "evidence_level": "live_verified",
        "current": after,
        "before": before,
        "after": after,
        "delta": delta,
        "unit": "%",
        "samples": len(rates),
    }


def _metric_smartscript_zero_token_hit_rate(ops_dir: Path) -> dict[str, Any]:
    records = _load_records_from_dir(ops_dir, "smartscripts")
    exec_records = [
        rec for rec in records if _is_smartscript_exec_receipt(rec) and not _is_dry_run_receipt(rec)
    ]
    if not exec_records:
        return {
            "evidence_level": "unmeasured",
            "current": None,
            "before": None,
            "after": None,
            "delta": None,
            "unit": "%",
            "native_blood_hit_rate": None,
            "receipt_count": 0,
            "zero_token_hits": 0,
            "native_blood_hits": 0,
            "samples": 0,
        }

    receipt_count = len(exec_records)
    zero_token_hits = sum(
        1 for rec in exec_records if _is_receipt_success(rec) and _is_zero_token_receipt(rec)
    )
    native_blood_hits = sum(1 for rec in exec_records if rec.get("native_blood") is True)
    current = round((zero_token_hits / receipt_count) * 100.0, 2)
    native_blood_hit_rate = round((native_blood_hits / receipt_count) * 100.0, 2)
    return {
        "evidence_level": "live_verified",
        "current": current,
        "before": None,
        "after": current,
        "delta": None,
        "unit": "%",
        "native_blood_hit_rate": native_blood_hit_rate,
        "receipt_count": receipt_count,
        "zero_token_hits": zero_token_hits,
        "native_blood_hits": native_blood_hits,
        "samples": receipt_count,
    }


def _metric_four_system_cost_roi(ops_dir: Path) -> dict[str, Any]:
    records = _load_records_from_dir(ops_dir, "cost")
    records.extend(_load_records_from_dir(ops_dir, "cascade"))
    rois: list[float] = []
    breakdown = {"s0_blood": 0, "s1_jev": 0, "s2_embedded": 0, "s2_swarm": 0}
    savings_usd: float | None = None

    for rec in records:
        roi = _extract_float(rec, ("roi", "roi_pct", "savings_pct"))
        if roi is not None:
            rois.append(round(roi, 2))
        sav = _extract_float(rec, ("savings_usd", "saved_usd"))
        if sav is not None:
            savings_usd = round(sav, 4)
        for key in breakdown:
            val = rec.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                breakdown[key] += int(val)

    has_breakdown = any(v > 0 for v in breakdown.values())
    if not rois and not has_breakdown and savings_usd is None:
        return {
            "evidence_level": "unmeasured",
            "current": None,
            "before": None,
            "after": None,
            "delta": None,
            "unit": "%",
            "savings_usd": None,
            "breakdown": breakdown,
            "samples": 0,
        }

    before, after, delta = _compute_before_after(rois)
    return {
        "evidence_level": "live_verified" if rois else "unit_verified",
        "current": after,
        "before": before,
        "after": after,
        "delta": delta,
        "unit": "%",
        "savings_usd": savings_usd,
        "breakdown": breakdown,
        "samples": len(records),
    }


def _metric_worktree_hygiene(common_dir: Path | None, ops_dir: Path) -> dict[str, Any]:
    active, stale, inspected = _read_worktrees(common_dir)
    if not inspected:
        return {
            "evidence_level": "unmeasured",
            "current": None,
            "active": None,
            "stale": None,
            "before": None,
            "after": None,
            "delta": None,
            "unit": "stale",
        }

    history_records = _load_records_from_dir(ops_dir, "telemetry")
    stale_history: list[float] = []
    for rec in history_records:
        val = _extract_float(rec, ("stale_worktrees", "prunable_worktrees"))
        if val is not None:
            stale_history.append(val)

    before: float | None = stale_history[0] if stale_history else None
    delta: float | None = round(float(stale) - before, 2) if before is not None else None
    return {
        "evidence_level": "live_verified",
        "current": stale,
        "active": active,
        "stale": stale,
        "before": int(before) if before is not None else None,
        "after": stale,
        "delta": delta,
        "unit": "stale",
    }


def _metric_organ_activations(ops_dir: Path) -> dict[str, Any]:
    records = _load_records_from_dir(ops_dir, "organ_activations")
    counts: list[float] = []
    for rec in records:
        val = _extract_float(rec, ("activated_count", "organs_active", "count"))
        if val is not None:
            counts.append(val)

    if not counts:
        target = ops_dir / "organ_activations"
        if target.is_dir():
            try:
                file_count = sum(1 for p in target.iterdir() if p.is_file())
            except OSError:
                file_count = 0
            if file_count > 0:
                return {
                    "evidence_level": "unit_verified",
                    "current": file_count,
                    "before": None,
                    "after": file_count,
                    "delta": None,
                    "unit": "organs",
                    "samples": file_count,
                }
        return {
            "evidence_level": "unmeasured",
            "current": None,
            "before": None,
            "after": None,
            "delta": None,
            "unit": "organs",
            "samples": 0,
        }

    before, after, delta = _compute_before_after(counts)
    return {
        "evidence_level": "live_verified",
        "current": int(after) if after is not None else None,
        "before": int(before) if before is not None else None,
        "after": int(after) if after is not None else None,
        "delta": delta,
        "unit": "organs",
        "samples": len(counts),
    }


def _metric_live_desktop_proof_pass_rate(ops_dir: Path) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    for subdir in ("desktop_proofs", "live_proofs", "ghost_hands", "captures"):
        records.extend(_load_records_from_dir(ops_dir, subdir))

    rates: list[float] = []
    passed = 0
    total = 0
    for rec in records:
        rate = _extract_float(rec, ("pass_rate_pct", "pass_rate"))
        if rate is not None:
            if 0.0 <= rate <= 1.0 and "pass_rate_pct" not in rec:
                rate *= 100.0
            rates.append(round(rate, 2))
            continue
        if isinstance(rec.get("passed"), bool):
            total += 1
            if rec["passed"]:
                passed += 1
            rates.append(round((passed / total) * 100.0, 2))

    if not rates:
        return {
            "evidence_level": "unmeasured",
            "current": None,
            "before": None,
            "after": None,
            "delta": None,
            "unit": "%",
            "samples": 0,
        }

    before, after, delta = _compute_before_after(rates)
    return {
        "evidence_level": "live_verified",
        "current": after,
        "before": before,
        "after": after,
        "delta": delta,
        "unit": "%",
        "samples": len(rates),
    }


def collect_compounding_scorecard(repo_root: str | Path | None = None) -> dict[str, Any]:
    """Collect the live release-over-release compounding scorecard."""
    started = time.perf_counter()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    _, common_dir = _resolve_git_dirs(root)
    ops_dir = root / ".ops"

    releases = _read_release_tags(common_dir)
    metrics = {
        "autopilot_tick_latency": _metric_autopilot_latency(ops_dir),
        "smartscript_hit_rate": _metric_smartscript_hit_rate(ops_dir),
        "smartscript_zero_token_hit_rate": _metric_smartscript_zero_token_hit_rate(ops_dir),
        "four_system_cost_roi": _metric_four_system_cost_roi(ops_dir),
        "worktree_hygiene": _metric_worktree_hygiene(common_dir, ops_dir),
        "organ_activations": _metric_organ_activations(ops_dir),
        "live_desktop_proof_pass_rate": _metric_live_desktop_proof_pass_rate(ops_dir),
    }

    live_verified: list[str] = []
    unit_verified: list[str] = []
    unmeasured: list[str] = []
    for key in _METRIC_KEYS:
        level = metrics[key]["evidence_level"]
        if level == "live_verified":
            live_verified.append(key)
        elif level == "unit_verified":
            unit_verified.append(key)
        else:
            unmeasured.append(key)

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return {
        "releases": releases,
        "elapsed_ms": elapsed_ms,
        "metrics": metrics,
        "evidence_summary": {
            "live_verified": live_verified,
            "unit_verified": unit_verified,
            "unmeasured": unmeasured,
            "counts": {
                "live_verified": len(live_verified),
                "unit_verified": len(unit_verified),
                "unmeasured": len(unmeasured),
            },
        },
    }


def format_compounding_scorecard(report: dict[str, Any]) -> str:
    """Format a compounding scorecard report in plain English."""
    releases = report.get("releases") or {}
    count = releases.get("count", 0)
    latest = releases.get("latest") or "none"
    previous = releases.get("previous") or "none"
    elapsed_ms = report.get("elapsed_ms", 0.0)
    metrics = report.get("metrics") or {}
    summary = (report.get("evidence_summary") or {}).get("counts") or {}

    lines = [
        "Release-Over-Release Compounding Scorecard",
        f"Releases: {count} (latest: {_sanitize_text(str(latest))}, previous: {_sanitize_text(str(previous))})",
        f"Collected in: {elapsed_ms} ms",
        (
            "Evidence: "
            f"{summary.get('live_verified', 0)} live_verified, "
            f"{summary.get('unit_verified', 0)} unit_verified, "
            f"{summary.get('unmeasured', 0)} unmeasured"
        ),
        "",
    ]

    for key in _METRIC_KEYS:
        label = _METRIC_LABELS[key]
        entry = metrics.get(key) or {}
        level = entry.get("evidence_level", "unmeasured")
        current = entry.get("current")
        before = entry.get("before")
        after = entry.get("after")
        delta = entry.get("delta")
        unit = entry.get("unit", "")

        if level == "unmeasured" or current is None:
            lines.append(f"- {label}: unmeasured (no receipts yet) [{level}]")
            continue

        if key == "worktree_hygiene":
            active = entry.get("active", 0)
            stale = entry.get("stale", 0)
            detail = f"{active} active, {stale} stale"
        elif key == "smartscript_zero_token_hit_rate":
            native_rate = entry.get("native_blood_hit_rate")
            receipt_count = entry.get("receipt_count", 0)
            native_text = f", native .blood: {native_rate}%" if native_rate is not None else ""
            detail = f"{current} {unit} ({receipt_count} receipts{native_text})".strip()
        else:
            detail = f"{current} {unit}".strip()

        if before is not None and after is not None and delta is not None:
            sign = "+" if delta > 0 else ""
            delta_text = f"before {before} -> after {after} (delta {sign}{delta} {unit})".strip()
            lines.append(f"- {label}: {detail} | {delta_text} [{level}]")
        else:
            lines.append(f"- {label}: {detail} | delta: unmeasured (no baseline) [{level}]")

    return "\n".join(lines)
