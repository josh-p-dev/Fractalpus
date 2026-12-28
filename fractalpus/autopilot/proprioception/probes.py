"""Fast, read-only, factual System-0 proprioception probes (<50ms, $0).

All probes:
- Are strictly read-only and never mutate repo or `.ops/` state.
- Gracefully handle missing `.ops/` files/directories and malformed lines.
- Use bounded reads so total collection time stays well under 50ms.
- Emit factual evidence only (no invented hard caps, no brittle sentiment/swear-word regex).
"""

from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .models import (
    HumanCorrectionCandidate,
    LatencyStats,
    ProbeSignal,
    ProprioceptionSnapshot,
)

# Bounded read limits to keep total snapshot collection <50ms.
_MAX_TAIL_BYTES = 131_072  # 128 KiB per JSONL file
_MAX_SHIFT_FILES = 200
_MAX_TELEMETRY_FILES = 16
_MAX_HUMAN_CANDIDATES = 20
_MAX_EXCERPT_CHARS = 320

# Privacy redaction patterns (secrets/tokens/API keys/absolute paths).
_RE_SECRET_KV = re.compile(
    r"(?i)\b(api[_-]?key|secret|token|password|passwd|authorization|bearer|x-api-key)\b"
    r"(\s*[:=]\s*|\s+)([\"']?)[A-Za-z0-9._\-/+]{8,}\3"
)
_RE_KEY_PREFIX = re.compile(
    r"\b(sk-[A-Za-z0-9_\-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|AIza[0-9A-Za-z\-_]{20,}|"
    r"xox[baprs]-[A-Za-z0-9\-]{12,}|eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,})\b"
)
_RE_WIN_PATH = re.compile(r"\b[A-Za-z]:\\(?:[^\\/:*?\"<>|\r\n\s]+\\)*[^\\/:*?\"<>|\r\n\s]*")
_RE_POSIX_ABS_PATH = re.compile(r"(?<!\w)/(?:Users|home|var|tmp|etc|opt|mnt|root)/[^\s\"')]+")

# Shift markdown parsing helpers.
_RE_MD_KEYVAL = re.compile(
    r"^\s*[-*]?\s*\*{0,2}([A-Za-z0-9_\- ]+)\*{0,2}\s*:\s*(.+?)\s*$"
)
_RE_HELP_CMD = re.compile(r"\bfractalpus\b[^\r\n]{0,80}\s--help\b")
_RE_PLAN_COUNCIL = re.compile(r"\bplan[-_]council\b", re.IGNORECASE)
_RE_NO_GH_ISSUE = re.compile(r"--no-gh-issue\b")

_COMPLETED_STATUSES = frozenset(
    {"done", "completed", "closed", "retired", "archived", "merged", "succeeded", "failed", "cancelled"}
)
_ACTIVE_STATUSES = frozenset({"active", "running", "in_progress", "open", "working", "queued"})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_dt(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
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
    return dt.astimezone(timezone.utc)


def _read_json_safe(path: Path) -> dict[str, Any] | list[Any] | None:
    try:
        if not path.is_file():
            return None
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        if isinstance(data, (dict, list)):
            return data
    except (OSError, ValueError, TypeError):
        return None
    return None


def _read_jsonl_tail(path: Path, max_bytes: int = _MAX_TAIL_BYTES) -> list[dict[str, Any]]:
    """Read dict records from the tail of a JSONL file, ignoring malformed lines."""
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                # Discard partial first line when seeking mid-file.
                fh.readline()
            raw = fh.read()
    except OSError:
        return []

    records: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _parse_shift_md(path: Path) -> dict[str, Any]:
    """Parse lightweight key: value frontmatter/bullets from a markdown shift card."""
    data: dict[str, Any] = {}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(16_384)
    except OSError:
        return data

    for line in text.splitlines():
        m = _RE_MD_KEYVAL.match(line)
        if not m:
            continue
        key = m.group(1).strip().lower().replace(" ", "_").replace("-", "_")
        val = m.group(2).strip().strip("`")
        if key not in data:
            data[key] = val
    return data


def _load_shift_cards(ops_dir: Path) -> list[dict[str, Any]]:
    shifts_dir = ops_dir / "shifts"
    if not shifts_dir.is_dir():
        return []

    cards: list[dict[str, Any]] = []
    try:
        entries = sorted(shifts_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    for entry in entries[:_MAX_SHIFT_FILES]:
        if entry.is_dir():
            continue
        suffix = entry.suffix.lower()
        card: dict[str, Any] | None = None
        if suffix == ".json":
            obj = _read_json_safe(entry)
            if isinstance(obj, dict):
                card = dict(obj)
        elif suffix == ".md":
            parsed = _parse_shift_md(entry)
            if parsed:
                card = parsed
        if card is None:
            continue
        card.setdefault("conversation_id", card.get("cid") or card.get("shift_id") or entry.stem)
        card["_source_file"] = entry.name
        cards.append(card)
    return cards


def _is_active_shift(card: dict[str, Any]) -> bool:
    if card.get("archived") is True:
        return False
    status = str(card.get("status") or card.get("state") or "").strip().lower()
    if status in _COMPLETED_STATUSES:
        return False
    if status in _ACTIVE_STATUSES:
        return True
    # If no explicit status, treat as active only when not marked completed/closed.
    return not bool(card.get("completed_at") or card.get("closed_at") or card.get("retired_at"))


def _is_unarchived_completed(card: dict[str, Any]) -> bool:
    if card.get("archived") is True:
        return False
    status = str(card.get("status") or card.get("state") or "").strip().lower()
    if status in _COMPLETED_STATUSES and status != "archived":
        return True
    return bool(card.get("completed_at") or card.get("closed_at") or card.get("retired_at"))


def _extract_tier(card: dict[str, Any]) -> str:
    raw = str(card.get("tier") or card.get("role") or card.get("level") or "").strip().upper()
    if raw.startswith("L0"):
        return "L0"
    if raw.startswith("L1"):
        return "L1"
    if raw.startswith("L2"):
        return "L2"
    if raw.startswith("L3"):
        return "L3"
    return raw


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        if math.isfinite(value):
            return int(value)
        return default
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return default
    return default


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, str):
        try:
            fval = float(value.strip())
            return fval if math.isfinite(fval) else None
        except ValueError:
            return None
    return None


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return round(sorted_vals[lo], 2)
    frac = rank - lo
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac, 2)


def _sanitize_excerpt(text: str) -> str:
    """Redact secrets, API keys, tokens, and absolute paths from text excerpts."""
    cleaned = _RE_KEY_PREFIX.sub("[REDACTED_SECRET]", text)
    cleaned = _RE_SECRET_KV.sub(r"\1\2[REDACTED]", cleaned)
    cleaned = _RE_WIN_PATH.sub("[REDACTED_PATH]", cleaned)
    cleaned = _RE_POSIX_ABS_PATH.sub("[REDACTED_PATH]", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > _MAX_EXCERPT_CHARS:
        cleaned = cleaned[: _MAX_EXCERPT_CHARS - 3] + "..."
    return cleaned


def _collect_telemetry_files(ops_dir: Path) -> list[Path]:
    candidates: list[Path] = []
    for rel in (
        "bus_telemetry.jsonl",
        "autopilot_history.jsonl",
        "autopilot.jsonl",
        "tool_log.jsonl",
        "cli_telemetry.jsonl",
    ):
        p = ops_dir / rel
        if p.is_file():
            candidates.append(p)

    tel_dir = ops_dir / "telemetry"
    if tel_dir.is_dir():
        try:
            extra = sorted(
                (p for p in tel_dir.iterdir() if p.is_file() and p.suffix.lower() == ".jsonl"),
                key=lambda p: p.name,
            )
            candidates.extend(extra)
        except OSError:
            pass

    return candidates[:_MAX_TELEMETRY_FILES]


def _load_telemetry_records(ops_dir: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in _collect_telemetry_files(ops_dir):
        records.extend(_read_jsonl_tail(path))
    return records


def _record_text(rec: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("command", "cmd", "tool", "action", "event", "message", "summary", "reason"):
        val = rec.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
    return " ".join(parts)


# ---------------------------------------------------------------------------
# Probe 1: role_inversion_ceremony_thrash
# ---------------------------------------------------------------------------
def _probe_role_inversion_ceremony_thrash(
    shifts: list[dict[str, Any]],
    telemetry: list[dict[str, Any]],
    now: datetime,
) -> ProbeSignal:
    cid_stats: dict[str, dict[str, int]] = {}

    for rec in telemetry:
        cid = str(rec.get("conversation_id") or rec.get("cid") or rec.get("shift_id") or "").strip()
        if not cid:
            continue
        bucket = cid_stats.setdefault(
            cid,
            {"plan_council": 0, "help_calls": 0, "hook_denials": 0, "direct_edits": 0},
        )
        text = _record_text(rec)
        if _RE_PLAN_COUNCIL.search(text):
            bucket["plan_council"] += 1
        if _RE_HELP_CMD.search(text):
            bucket["help_calls"] += 1
        if "hook" in text.lower() and ("deny" in text.lower() or "denied" in text.lower()):
            bucket["hook_denials"] += 1
        event_name = str(rec.get("event") or rec.get("tool") or "").lower()
        if event_name in ("edit_file", "write_file", "direct_edit", "file_edit"):
            bucket["direct_edits"] += 1

    active_l1_l2 = 0
    flagged: list[str] = []
    evidence: list[str] = []
    total_plan_council = 0
    total_hook_denials = 0
    total_direct_edits = 0

    for card in shifts:
        if not _is_active_shift(card):
            continue
        tier = _extract_tier(card)
        if tier not in ("L1", "L2"):
            continue
        active_l1_l2 += 1
        cid = str(card.get("conversation_id") or "unknown")
        started = (
            _parse_iso_dt(card.get("started_at"))
            or _parse_iso_dt(card.get("created_at"))
            or _parse_iso_dt(card.get("timestamp_utc"))
        )
        elapsed_min = round((now - started).total_seconds() / 60.0, 1) if started else 0.0

        children = card.get("children")
        if isinstance(children, list):
            children_spawned = len(children)
        else:
            children_spawned = _as_int(
                card.get("children_spawned")
                or card.get("l2_count")
                or card.get("l3_count")
                or card.get("spawned_count"),
                0,
            )

        tstats = cid_stats.get(cid, {})
        plan_council_calls = _as_int(card.get("plan_council_calls"), 0) + tstats.get("plan_council", 0)
        help_calls = _as_int(card.get("help_calls"), 0) + tstats.get("help_calls", 0)
        hook_denials = _as_int(card.get("hook_denials"), 0) + tstats.get("hook_denials", 0)
        direct_edits = _as_int(card.get("direct_edits"), 0) + tstats.get("direct_edits", 0)

        total_plan_council += plan_council_calls
        total_hook_denials += hook_denials
        total_direct_edits += direct_edits

        if (children_spawned == 0 and (elapsed_min >= 5.0 or plan_council_calls >= 2 or direct_edits >= 3)) or (
            plan_council_calls >= 3 or hook_denials >= 2
        ):
            flagged.append(cid)
            evidence.append(
                f"{tier} {cid} elapsed={elapsed_min:.1f}m, children_spawned={children_spawned}, "
                f"plan_council_calls={plan_council_calls}, help_calls={help_calls}, "
                f"hook_denials={hook_denials}, direct_edits={direct_edits}"
            )

    severity = "info"
    if flagged:
        severity = "warn" if len(flagged) == 1 else "high"

    summary = (
        f"{len(flagged)}/{active_l1_l2} active L1/L2 shifts show ceremony thrash or zero-child inversion"
        if active_l1_l2
        else "No active L1/L2 shift cards found"
    )
    return ProbeSignal(
        probe="role_inversion_ceremony_thrash",
        severity_hint=severity,
        summary=summary,
        metrics={
            "active_l1_l2_shifts": active_l1_l2,
            "flagged_shifts": len(flagged),
            "plan_council_calls": total_plan_council,
            "hook_denials": total_hook_denials,
            "direct_edits": total_direct_edits,
        },
        evidence=evidence[:10],
        affected_cids=flagged[:10],
    )


# ---------------------------------------------------------------------------
# Probe 2: org_shape_sidebar_hygiene
# ---------------------------------------------------------------------------
def _probe_org_shape_sidebar_hygiene(shifts: list[dict[str, Any]]) -> ProbeSignal:
    active_cos = 0
    active_domain_l1 = 0
    l0_direct_snipers = 0
    l1_delegations = 0
    unarchived_completed: list[str] = []

    for card in shifts:
        cid = str(card.get("conversation_id") or "unknown")
        role = str(card.get("role") or card.get("kind") or "").strip().lower()
        tier = _extract_tier(card)
        parent_tier = str(card.get("parent_tier") or card.get("launched_by_tier") or "").strip().upper()

        if _is_active_shift(card):
            if role in ("chief_of_staff", "cos") or "chief_of_staff" in role:
                active_cos += 1
            elif tier == "L1":
                active_domain_l1 += 1

            if role == "sniper" or card.get("is_sniper") is True:
                if parent_tier == "L0":
                    l0_direct_snipers += 1
                elif parent_tier == "L1":
                    l1_delegations += 1
            elif parent_tier == "L1" and tier in ("L2", "L3", "WORKER"):
                l1_delegations += 1
        elif _is_unarchived_completed(card):
            unarchived_completed.append(cid)

    evidence: list[str] = [
        f"active_chief_of_staff={active_cos}, active_domain_l1={active_domain_l1}",
        f"l0_direct_snipers={l0_direct_snipers}, l1_delegations={l1_delegations}",
    ]
    if unarchived_completed:
        evidence.append(
            f"unarchived_completed={len(unarchived_completed)} (bus tidy candidates: "
            f"{', '.join(unarchived_completed[:5])})"
        )

    severity = "info"
    if active_cos > active_domain_l1 and active_cos >= 2:
        severity = "warn"
    elif len(unarchived_completed) >= 5:
        severity = "warn"

    summary = (
        f"CoS={active_cos}, Domain L1={active_domain_l1}, "
        f"L0-snipers={l0_direct_snipers}, L1-delegations={l1_delegations}, "
        f"unarchived={len(unarchived_completed)}"
    )
    return ProbeSignal(
        probe="org_shape_sidebar_hygiene",
        severity_hint=severity,
        summary=summary,
        metrics={
            "active_chief_of_staff": active_cos,
            "active_domain_l1": active_domain_l1,
            "l0_direct_snipers": l0_direct_snipers,
            "l1_delegations": l1_delegations,
            "unarchived_completed_count": len(unarchived_completed),
        },
        evidence=evidence,
        affected_cids=unarchived_completed[:10],
    )


# ---------------------------------------------------------------------------
# Probe 3: board_truth_liveness
# ---------------------------------------------------------------------------
def _probe_board_truth_liveness(
    ops_dir: Path,
    shifts: list[dict[str, Any]],
    telemetry: list[dict[str, Any]],
    now: datetime,
) -> ProbeSignal:
    active_agents = sum(1 for c in shifts if _is_active_shift(c))
    cache = _read_json_safe(ops_dir / "board_audit_cache.json")
    cache_dict = cache if isinstance(cache, dict) else {}

    hours_since_update: float | None = _as_float(cache_dict.get("hours_since_last_board_update"))
    if hours_since_update is None:
        last_update = _parse_iso_dt(
            cache_dict.get("last_board_update_utc")
            or cache_dict.get("updated_at")
            or cache_dict.get("timestamp_utc")
        )
        if last_update is not None:
            hours_since_update = round((now - last_update).total_seconds() / 3600.0, 2)

    active_board_issues = _as_int(cache_dict.get("active_board_issues"), 0)
    recent_merged_prs = _as_int(cache_dict.get("recent_merged_prs"), 0)

    no_gh_issue_count = 0
    for rec in telemetry:
        if rec.get("no_gh_issue") is True or _RE_NO_GH_ISSUE.search(_record_text(rec)):
            no_gh_issue_count += 1

    evidence: list[str] = []
    if hours_since_update is not None:
        evidence.append(f"hours_since_last_board_update={hours_since_update}")
    evidence.append(f"active_board_issues={active_board_issues}, active_agents={active_agents}")
    if recent_merged_prs:
        evidence.append(f"recent_merged_prs={recent_merged_prs}")
    if no_gh_issue_count:
        evidence.append(f"no_gh_issue_count={no_gh_issue_count}")

    blind_board = active_agents > 1 and active_board_issues == 0
    severity = "warn" if (blind_board or no_gh_issue_count > 0) else "info"
    summary = (
        f"active_agents={active_agents}, active_board_issues={active_board_issues}, "
        f"no_gh_issue={no_gh_issue_count}"
        + (f", stale_hours={hours_since_update}" if hours_since_update is not None else "")
    )
    return ProbeSignal(
        probe="board_truth_liveness",
        severity_hint=severity,
        summary=summary,
        metrics={
            "active_agents": active_agents,
            "active_board_issues": active_board_issues,
            "recent_merged_prs": recent_merged_prs,
            "hours_since_last_board_update": hours_since_update,
            "no_gh_issue_count": no_gh_issue_count,
            "blind_board": blind_board,
        },
        evidence=evidence,
        affected_cids=[],
    )


# ---------------------------------------------------------------------------
# Probe 4: tool_amnesia_friction
# ---------------------------------------------------------------------------
def _probe_tool_amnesia_friction(ops_dir: Path, telemetry: list[dict[str, Any]]) -> ProbeSignal:
    help_calls = 0
    hook_denials = 0
    slow_cli_calls = 0
    slow_threshold_ms = 5000.0

    for rec in telemetry:
        text = _record_text(rec)
        if _RE_HELP_CMD.search(text):
            help_calls += 1
        tl = text.lower()
        if "hook" in tl and ("deny" in tl or "denied" in tl or "blocked" in tl):
            hook_denials += 1
        dur = _as_float(rec.get("duration_ms") or rec.get("elapsed_ms") or rec.get("latency_ms"))
        if dur is not None and dur >= slow_threshold_ms:
            slow_cli_calls += 1

    # Check consecutive degraded autopilot ticks.
    consecutive_degraded = 0
    status_obj = _read_json_safe(ops_dir / "autopilot_status.json")
    current_status = ""
    if isinstance(status_obj, dict):
        current_status = str(status_obj.get("status") or "").strip().lower()
        consecutive_degraded = _as_int(status_obj.get("consecutive_degraded_ticks"), 0)

    history = _read_jsonl_tail(ops_dir / "autopilot_history.jsonl")
    if history:
        streak = 0
        for rec in reversed(history):
            st = str(rec.get("status") or "").strip().lower()
            if st == "degraded":
                streak += 1
            else:
                break
        consecutive_degraded = max(consecutive_degraded, streak)
    elif current_status == "degraded" and consecutive_degraded == 0:
        consecutive_degraded = 1

    evidence: list[str] = [
        f"help_calls={help_calls}, hook_denials={hook_denials}, slow_cli_calls={slow_cli_calls}",
        f"autopilot_consecutive_degraded_ticks={consecutive_degraded}",
    ]
    severity = "info"
    if consecutive_degraded >= 2:
        severity = "high"
    elif help_calls >= 3 or hook_denials >= 2 or slow_cli_calls >= 2:
        severity = "warn"

    summary = (
        f"help={help_calls}, hook_denials={hook_denials}, slow_cli={slow_cli_calls}, "
        f"autopilot_degraded_streak={consecutive_degraded}"
    )
    return ProbeSignal(
        probe="tool_amnesia_friction",
        severity_hint=severity,
        summary=summary,
        metrics={
            "help_calls": help_calls,
            "hook_denials": hook_denials,
            "slow_cli_calls": slow_cli_calls,
            "autopilot_consecutive_degraded_ticks": consecutive_degraded,
            "autopilot_current_status": current_status or "unknown",
        },
        evidence=evidence,
        affected_cids=[],
    )


# ---------------------------------------------------------------------------
# Probe 5: continuous_latency_telemetry
# ---------------------------------------------------------------------------
_LATENCY_OPS = ("bus launch", "bus retire", "autopilot", "doctor")


def _classify_latency_op(rec: dict[str, Any]) -> str | None:
    op = str(rec.get("operation") or rec.get("op") or rec.get("command") or rec.get("cmd") or "").lower()
    if not op:
        return None
    if "bus launch" in op or "bus_launch" in op:
        return "bus launch"
    if "bus retire" in op or "bus_retire" in op:
        return "bus retire"
    if "autopilot" in op:
        return "autopilot"
    if "doctor" in op:
        return "doctor"
    return None


def _probe_continuous_latency_telemetry(
    telemetry: list[dict[str, Any]],
) -> tuple[ProbeSignal, list[LatencyStats]]:
    buckets: dict[str, list[float]] = {op: [] for op in _LATENCY_OPS}
    time_bounds: dict[str, list[datetime]] = {op: [] for op in _LATENCY_OPS}

    for rec in telemetry:
        op = _classify_latency_op(rec)
        if op is None:
            continue
        dur = _as_float(rec.get("duration_ms") or rec.get("elapsed_ms") or rec.get("latency_ms"))
        if dur is None or dur < 0:
            continue
        buckets[op].append(dur)
        ts = _parse_iso_dt(rec.get("timestamp_utc") or rec.get("timestamp") or rec.get("ts"))
        if ts is not None:
            time_bounds[op].append(ts)

    latencies: list[LatencyStats] = []
    evidence: list[str] = []
    metrics: dict[str, Any] = {}

    for op in _LATENCY_OPS:
        vals = sorted(buckets[op])
        if not vals:
            continue
        ts_list = time_bounds[op]
        window_sec = 0
        if len(ts_list) >= 2:
            window_sec = int(max(0.0, (max(ts_list) - min(ts_list)).total_seconds()))
        stats = LatencyStats(
            operation=op,
            count=len(vals),
            p50_ms=_percentile(vals, 50.0),
            p95_ms=_percentile(vals, 95.0),
            max_ms=round(vals[-1], 2),
            sample_window_sec=window_sec,
        )
        latencies.append(stats)
        evidence.append(
            f"{op}: count={stats.count}, p50={stats.p50_ms}ms, p95={stats.p95_ms}ms, max={stats.max_ms}ms"
        )
        key = op.replace(" ", "_")
        metrics[f"{key}_p95_ms"] = stats.p95_ms
        metrics[f"{key}_count"] = stats.count

    summary = (
        f"Collected latency stats for {len(latencies)}/{len(_LATENCY_OPS)} operations"
        if latencies
        else "No latency telemetry samples available"
    )
    signal = ProbeSignal(
        probe="continuous_latency_telemetry",
        severity_hint="info",
        summary=summary,
        metrics=metrics,
        evidence=evidence,
        affected_cids=[],
    )
    return signal, latencies


# ---------------------------------------------------------------------------
# Probe 6: human_correction_escaped_detection
# ---------------------------------------------------------------------------
def _iter_human_candidate_files(ops_dir: Path) -> Iterable[Path]:
    for rel in (
        "comms/human_messages.jsonl",
        "comms/inbox.jsonl",
        "human_messages.jsonl",
        "transcripts/recent.jsonl",
    ):
        p = ops_dir / rel
        if p.is_file():
            yield p


def _probe_human_correction_escaped_detection(
    ops_dir: Path,
    shifts: list[dict[str, Any]],
) -> tuple[ProbeSignal, list[HumanCorrectionCandidate], int]:
    candidates: list[HumanCorrectionCandidate] = []
    for path in _iter_human_candidate_files(ops_dir):
        for idx, rec in enumerate(_read_jsonl_tail(path)):
            role = str(rec.get("role") or rec.get("sender_role") or rec.get("sender") or "").strip().lower()
            if role not in ("user", "human", "founder", "operator"):
                continue
            raw_text = rec.get("text") or rec.get("content") or rec.get("message") or ""
            if not isinstance(raw_text, str) or not raw_text.strip():
                continue
            candidates.append(
                HumanCorrectionCandidate(
                    conversation_id=str(rec.get("conversation_id") or rec.get("cid") or path.stem),
                    role=role,
                    timestamp_utc=str(rec.get("timestamp_utc") or rec.get("timestamp") or ""),
                    excerpt_sanitized=_sanitize_excerpt(raw_text),
                    turn_index=_as_int(rec.get("turn_index"), idx),
                )
            )
            if len(candidates) >= _MAX_HUMAN_CANDIDATES:
                break
        if len(candidates) >= _MAX_HUMAN_CANDIDATES:
            break

    active_shift_ids = {
        str(c.get("conversation_id") or c.get("shift_id") or "")
        for c in shifts
        if _is_active_shift(c)
    }
    active_shift_ids.discard("")

    rsi_events = _read_jsonl_tail(ops_dir / "rsi" / "events.jsonl")
    founder_interventions = 0
    for ev in rsi_events:
        ev_type = str(ev.get("event_type") or ev.get("type") or ev.get("event") or "").strip()
        if ev_type != "HUMAN_INTERVENTION_ESCAPED_DETECTION":
            continue
        ev_shift = str(ev.get("shift_id") or ev.get("conversation_id") or ev.get("cid") or "")
        if not active_shift_ids or not ev_shift or ev_shift in active_shift_ids:
            founder_interventions += 1

    severity = "warn" if founder_interventions > 0 else "info"
    evidence: list[str] = [
        f"founder_interventions_per_shift={founder_interventions}",
        f"sanitized_candidates_extracted={len(candidates)}",
    ]
    summary = (
        f"founder_interventions_per_shift={founder_interventions} (target 0), "
        f"{len(candidates)} sanitized human message candidate(s) ready for S1"
    )
    signal = ProbeSignal(
        probe="human_correction_escaped_detection",
        severity_hint=severity,
        summary=summary,
        metrics={
            "founder_interventions_per_shift": founder_interventions,
            "candidates_extracted": len(candidates),
            "target": 0,
        },
        evidence=evidence,
        affected_cids=sorted({c.conversation_id for c in candidates})[:10],
    )
    return signal, candidates, founder_interventions


def collect_proprioception_snapshot(
    repo_root: Path,
    now_utc: datetime | None = None,
) -> ProprioceptionSnapshot:
    """Collect a fast, read-only System-0 proprioception snapshot for ``repo_root``."""
    t0 = time.perf_counter()
    root = Path(repo_root)
    ops_dir = root / ".ops"
    now = now_utc if now_utc is not None else _utc_now()

    shifts = _load_shift_cards(ops_dir)
    telemetry = _load_telemetry_records(ops_dir)

    sig_role = _probe_role_inversion_ceremony_thrash(shifts, telemetry, now)
    sig_org = _probe_org_shape_sidebar_hygiene(shifts)
    sig_board = _probe_board_truth_liveness(ops_dir, shifts, telemetry, now)
    sig_friction = _probe_tool_amnesia_friction(ops_dir, telemetry)
    sig_latency, latencies = _probe_continuous_latency_telemetry(telemetry)
    sig_human, human_candidates, founder_interventions = _probe_human_correction_escaped_detection(
        ops_dir, shifts
    )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return ProprioceptionSnapshot(
        timestamp_utc=_iso_utc(now),
        repo_root=str(root),
        elapsed_ms=elapsed_ms,
        signals=[sig_role, sig_org, sig_board, sig_friction, sig_latency, sig_human],
        latencies=latencies,
        human_correction_candidates=human_candidates,
        founder_interventions_per_shift=founder_interventions,
        raw_counts={
            "shift_cards": len(shifts),
            "active_shifts": sum(1 for c in shifts if _is_active_shift(c)),
            "telemetry_records": len(telemetry),
            "human_candidates": len(human_candidates),
            "latency_operations": len(latencies),
        },
    )
