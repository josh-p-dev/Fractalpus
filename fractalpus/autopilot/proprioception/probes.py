# cli-only-intentional: reason=pre-existing CLI proprioception probe touched only for bare scripts.* import cleanup (#5625) expiry=2027-06-30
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
import os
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
from .release_stall_probe import probe_main_ci_red_release_stall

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


def _resolve_shift_dirs(ops_dir: Path, repo_root: Path | None = None) -> list[Path]:
    """Return deduplicated shift directories: local ``.ops/shifts`` plus active external ops shifts dir."""
    candidates: list[Path] = [ops_dir / "shifts"]

    # Explicit environment overrides (repo-agnostic, zero hardcoded machine-local paths).
    env_shifts = os.environ.get("FRACTALPUS_SHIFTS_DIR", "").strip()
    if env_shifts:
        candidates.append(Path(env_shifts))

    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        env_ops_path = Path(env_ops)
        candidates.append(env_ops_path / "shifts")

    # Config-based resolver via pcp_engine.resolve_shifts_dir when available.
    if repo_root is not None:
        try:
            from fractalpus._paths import load_plugin_script  # noqa: PLC0415

            pcp_engine = load_plugin_script("pcp_engine")
            resolved = pcp_engine.resolve_shifts_dir(repo_root)
            if resolved is not None:
                candidates.append(Path(resolved))
        except Exception:  # noqa: BLE001
            pass

    seen: set[str] = set()
    unique: list[Path] = []
    for path in candidates:
        try:
            key = str(path.resolve()).lower()
        except OSError:
            key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        if path.is_dir():
            unique.append(path)
    return unique


def _load_shift_cards(ops_dir: Path, repo_root: Path | None = None) -> list[dict[str, Any]]:
    shift_dirs = _resolve_shift_dirs(ops_dir, repo_root=repo_root)
    if not shift_dirs:
        return []

    deduped: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}
    for shifts_dir in shift_dirs:
        try:
            entries = sorted(shifts_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue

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
            cid = str(card.get("conversation_id") or card.get("cid") or card.get("shift_id") or entry.stem)
            card.setdefault("conversation_id", cid)
            card["_source_file"] = entry.name
            card["_source_dir"] = str(shifts_dir.name)
            try:
                mtime_ns = entry.stat().st_mtime_ns
            except OSError:
                mtime_ns = 0
            rank = (1 if _is_active_shift(card) else 0, mtime_ns)
            prev = deduped.get(cid)
            if prev is None or rank >= prev[0]:
                deduped[cid] = (rank, card)

    return [card for _, card in deduped.values()]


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
            or cache_dict.get("generated_at")
        )
        if last_update is None:
            gen_epoch = _as_float(cache_dict.get("generated_at_epoch"))
            if gen_epoch is not None and gen_epoch > 0:
                try:
                    last_update = datetime.fromtimestamp(gen_epoch, tz=timezone.utc)
                except (OSError, OverflowError, ValueError):
                    last_update = None
        if last_update is not None:
            hours_since_update = round(max(0.0, (now - last_update).total_seconds()) / 3600.0, 2)

    if "active_board_issues" in cache_dict and cache_dict.get("active_board_issues") is not None:
        active_board_issues = _as_int(cache_dict.get("active_board_issues"), 0)
    else:
        active_board_issues = _as_int(
            cache_dict.get("open_issues")
            or cache_dict.get("stale_in_progress")
            or cache_dict.get("total_findings"),
            0,
        )
    recent_merged_prs = _as_int(
        cache_dict.get("recent_merged_prs")
        if cache_dict.get("recent_merged_prs") is not None
        else cache_dict.get("merged_prs"),
        0,
    )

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

    # Check consecutive degraded autopilot ticks and live daemon status.
    consecutive_degraded = 0
    current_status = ""
    for status_filename in (
        "autopilot_status.json",
        "autopilot_daemon.json",
        "autopilot_heartbeat.json",
    ):
        status_obj = _read_json_safe(ops_dir / status_filename)
        if not isinstance(status_obj, dict):
            continue
        candidate_status = str(
            status_obj.get("status") or status_obj.get("state") or ""
        ).strip().lower()
        if candidate_status and not current_status:
            current_status = candidate_status
        consecutive_degraded = max(
            consecutive_degraded,
            _as_int(status_obj.get("consecutive_degraded_ticks"), 0),
        )
        if current_status:
            break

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
    ops_dir: Path | None = None,
) -> tuple[ProbeSignal, list[LatencyStats]]:
    buckets: dict[str, list[float]] = {op: [] for op in _LATENCY_OPS}
    time_bounds: dict[str, list[datetime]] = {op: [] for op in _LATENCY_OPS}

    def _ingest_record(rec: dict[str, Any]) -> None:
        op = _classify_latency_op(rec)
        if op is None:
            return
        dur = _as_float(rec.get("duration_ms") or rec.get("elapsed_ms") or rec.get("latency_ms"))
        if dur is None or dur < 0:
            return
        buckets[op].append(dur)
        ts = _parse_iso_dt(
            rec.get("timestamp_utc")
            or rec.get("timestamp")
            or rec.get("ts")
            or rec.get("last_tick_utc")
            or rec.get("ran_utc")
        )
        if ts is not None:
            time_bounds[op].append(ts)

    for rec in telemetry:
        _ingest_record(rec)

    if ops_dir is not None:
        daemon_obj = _read_json_safe(ops_dir / "autopilot_daemon.json")
        if isinstance(daemon_obj, dict):
            top_dur = _as_float(daemon_obj.get("duration_ms"))
            if top_dur is not None and top_dur >= 0:
                _ingest_record(
                    {
                        "operation": "autopilot",
                        "duration_ms": top_dur,
                        "timestamp_utc": daemon_obj.get("last_tick_utc"),
                    }
                )
            subsystems = daemon_obj.get("subsystems")
            if isinstance(subsystems, dict):
                for sub_name, sub_data in subsystems.items():
                    if not isinstance(sub_data, dict):
                        continue
                    sub_dur = _as_float(sub_data.get("duration_ms"))
                    if sub_dur is not None and sub_dur > 0:
                        _ingest_record(
                            {
                                "operation": f"autopilot:{sub_name}",
                                "duration_ms": sub_dur,
                                "timestamp_utc": sub_data.get("ran_utc"),
                            }
                        )
        for extra_rel in ("rsi/events.jsonl", "hook_watchdog_events.jsonl"):
            for rec in _read_jsonl_tail(ops_dir / extra_rel):
                _ingest_record(rec)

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


# ---------------------------------------------------------------------------
# Probe 7: proprioception_ci_latency_gate
# ---------------------------------------------------------------------------
_RE_WORKFLOW_ON_INLINE = re.compile(r"(?m)^on:\s*\[([^\]]*)\]")
_RE_WORKFLOW_PR_KEY = re.compile(r"^(\s+)(pull_request(?:_target)?)\s*:(?:\s*(?:#.*)?$|\s+\{.*\}\s*$)")
_RE_WORKFLOW_ON_SCALAR = re.compile(r"(?m)^on:\s*pull_request(?:_target)?\s*$")
_RE_WORKFLOW_PR_LIST_ITEM = re.compile(r"^\s+-\s*pull_request(?:_target)?\s*(?:#.*)?$")
_RE_WORKFLOW_PATHS_KEY = re.compile(r"^\s+paths\s*:")
_RE_YAML_JOBS_HEADER = re.compile(r"(?m)^jobs:\s*(?:#.*)?$")
_RE_YAML_JOB_KEY = re.compile(r"^  ([A-Za-z0-9_-]+):\s*(?:#.*)?$")


def _classify_pr_trigger(text: str) -> tuple[bool, bool]:
    """Return ``(triggers_pr, is_path_filtered)`` for workflow YAML text.

    A workflow is considered ``is_path_filtered=True`` when every
    ``pull_request`` / ``pull_request_target`` trigger in its ``on:`` block
    declares a workflow-level ``paths:`` filter.
    """
    if _RE_WORKFLOW_ON_SCALAR.search(text):
        return True, False

    inline_match = _RE_WORKFLOW_ON_INLINE.search(text)
    if inline_match:
        items = [tok.strip().strip("'\"").lower() for tok in inline_match.group(1).split(",")]
        if "pull_request" in items or "pull_request_target" in items:
            return True, False
        return False, False

    on_match = re.search(r"(?m)^on:\s*(?:#.*)?$", text)
    if not on_match:
        return False, False

    block_lines: list[str] = []
    for line in text[on_match.end() :].splitlines():
        if line and not line[0].isspace() and not line.startswith("#"):
            break
        block_lines.append(line)

    saw_unconditional = False
    saw_path_filtered = False
    idx = 0
    while idx < len(block_lines):
        raw = block_lines[idx]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        if _RE_WORKFLOW_PR_LIST_ITEM.match(raw):
            saw_unconditional = True
            idx += 1
            continue
        pr_match = _RE_WORKFLOW_PR_KEY.match(raw)
        if pr_match:
            pr_indent = len(pr_match.group(1))
            has_paths = False
            idx += 1
            while idx < len(block_lines):
                sub = block_lines[idx]
                sub_stripped = sub.strip()
                if not sub_stripped or sub_stripped.startswith("#"):
                    idx += 1
                    continue
                sub_indent = len(sub) - len(sub.lstrip())
                if sub_indent <= pr_indent:
                    break
                if _RE_WORKFLOW_PATHS_KEY.match(sub):
                    has_paths = True
                idx += 1
            if has_paths:
                saw_path_filtered = True
            else:
                saw_unconditional = True
            continue
        idx += 1

    triggers_pr = saw_unconditional or saw_path_filtered
    is_path_filtered = saw_path_filtered and not saw_unconditional
    return triggers_pr, is_path_filtered


def _extract_pr_workflow_jobs_classified(workflow_path: Path) -> tuple[list[str], list[str]]:
    """Return ``(unconditional_jobs, path_filtered_jobs)`` for a workflow file."""
    try:
        text = workflow_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], []

    triggers_pr, is_path_filtered = _classify_pr_trigger(text)
    if not triggers_pr:
        return [], []

    jobs_match = _RE_YAML_JOBS_HEADER.search(text)
    if jobs_match is None:
        return [], []

    job_names: list[str] = []
    for line in text[jobs_match.end() :].splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            break
        jm = _RE_YAML_JOB_KEY.match(line)
        if jm:
            job_names.append(jm.group(1))

    if is_path_filtered:
        return [], job_names
    return job_names, []


def _extract_pr_workflow_jobs(
    workflow_path: Path,
    *,
    include_path_filtered: bool = False,
) -> list[str]:
    """Return job names for a workflow that triggers on ``pull_request``.

    By default, workflows gated by a workflow-level ``paths:`` filter under
    ``on: pull_request:`` are excluded so specialized/path-gated workflows do
    not inflate unconditional PR job counts.
    """
    unconditional, path_filtered = _extract_pr_workflow_jobs_classified(workflow_path)
    if include_path_filtered:
        return unconditional + path_filtered
    return unconditional


def _read_ci_latency_cache(ops_dir: Path) -> tuple[float | None, float | None, str]:
    """Read cached PR gate durations (median_s, max_s, source) offline (<2ms)."""
    for rel in ("ci_latency_cache.json", "ci_checks_cache.json", "pr_ci_latency.json"):
        path = ops_dir / rel
        obj = _read_json_safe(path)
        if not isinstance(obj, dict):
            continue
        median_s = _as_float(obj.get("median_pr_gate_s"))
        max_s = _as_float(obj.get("max_pr_gate_s"))
        durations: list[float] = []
        raw_durs = obj.get("durations_s")
        if isinstance(raw_durs, list):
            for val in raw_durs:
                f = _as_float(val)
                if f is not None and f >= 0.0:
                    durations.append(f)
        checks = obj.get("checks") or obj.get("pr_checks")
        if isinstance(checks, list):
            for item in checks:
                if not isinstance(item, dict):
                    continue
                ds = _as_float(item.get("duration_s"))
                if ds is None:
                    dm = _as_float(item.get("duration_ms"))
                    if dm is not None:
                        ds = dm / 1000.0
                if ds is not None and ds >= 0.0:
                    durations.append(ds)
        if durations:
            durations.sort()
            if median_s is None:
                median_s = _percentile(durations, 50.0)
            if max_s is None:
                max_s = round(durations[-1], 2)
        if median_s is not None or max_s is not None:
            return median_s, max_s, rel
    return None, None, ""


def _probe_ci_latency_gate(repo_root: Path, ops_dir: Path) -> ProbeSignal:
    """Self-detector for PR CI fanout bloat (>2 unconditional PR jobs) or latency bloat (median >60s)."""
    wf_dir = repo_root / ".github" / "workflows"
    pr_workflow_count = 0
    pr_job_names: list[str] = []
    path_filtered_workflow_count = 0
    path_filtered_job_names: list[str] = []
    if wf_dir.is_dir():
        try:
            wf_files = sorted(
                p for p in wf_dir.iterdir() if p.is_file() and p.suffix.lower() in (".yml", ".yaml")
            )
        except OSError:
            wf_files = []
        for wf in wf_files[:100]:
            unconditional_jobs, path_filtered_jobs = _extract_pr_workflow_jobs_classified(wf)
            if unconditional_jobs:
                pr_workflow_count += 1
                for jname in unconditional_jobs:
                    pr_job_names.append(f"{wf.stem}:{jname}")
            if path_filtered_jobs:
                path_filtered_workflow_count += 1
                for jname in path_filtered_jobs:
                    path_filtered_job_names.append(f"{wf.stem}:{jname}")

    pr_job_count = len(pr_job_names)
    path_filtered_job_count = len(path_filtered_job_names)
    median_s, max_s, cache_source = _read_ci_latency_cache(ops_dir)

    breaches: list[str] = []
    if pr_job_count > 2:
        breaches.append(f"pr_job_count={pr_job_count}>2")
    if median_s is not None and median_s > 60.0:
        breaches.append(f"median_pr_gate_s={median_s}>60.0")

    severity = "info"
    if len(breaches) >= 2 or pr_job_count > 5 or (median_s is not None and median_s > 180.0):
        severity = "high"
    elif breaches:
        severity = "warn"

    evidence: list[str] = [
        f"pr_workflows={pr_workflow_count}, pr_jobs={pr_job_count}",
    ]
    if pr_job_names:
        evidence.append(f"jobs={', '.join(pr_job_names[:10])}")
    if path_filtered_job_count:
        evidence.append(
            f"path_filtered_workflows={path_filtered_workflow_count}, "
            f"path_filtered_jobs={path_filtered_job_count}"
        )
    if median_s is not None:
        evidence.append(
            f"median_pr_gate_s={median_s}, max_pr_gate_s={max_s}, source={cache_source}"
        )
    if breaches:
        evidence.append(f"breaches={'; '.join(breaches)}")

    summary = (
        f"PR CI gate bloat detected ({'; '.join(breaches)})"
        if breaches
        else f"PR CI gate healthy (pr_jobs={pr_job_count}"
        + (f", path_filtered_jobs={path_filtered_job_count}" if path_filtered_job_count else "")
        + (f", median={median_s}s" if median_s is not None else "")
        + ")"
    )
    return ProbeSignal(
        probe="proprioception_ci_latency_gate",
        severity_hint=severity,
        summary=summary,
        metrics={
            "pr_workflow_count": pr_workflow_count,
            "pr_job_count": pr_job_count,
            "pr_job_names": pr_job_names[:20],
            "path_filtered_workflow_count": path_filtered_workflow_count,
            "path_filtered_job_count": path_filtered_job_count,
            "path_filtered_job_names": path_filtered_job_names[:20],
            "median_pr_gate_s": median_s,
            "max_pr_gate_s": max_s,
            "cache_source": cache_source or None,
            "breaches": breaches,
        },
        evidence=evidence,
        affected_cids=[],
    )


def collect_proprioception_snapshot(
    repo_root: Path,
    now_utc: datetime | None = None,
) -> ProprioceptionSnapshot:
    """Collect a fast, read-only System-0 proprioception snapshot for ``repo_root``."""
    t0 = time.perf_counter()
    root = Path(repo_root)
    ops_dir = root / ".ops"
    now = now_utc if now_utc is not None else _utc_now()

    shifts = _load_shift_cards(ops_dir, repo_root=root)
    telemetry = _load_telemetry_records(ops_dir)

    sig_role = _probe_role_inversion_ceremony_thrash(shifts, telemetry, now)
    sig_org = _probe_org_shape_sidebar_hygiene(shifts)
    sig_board = _probe_board_truth_liveness(ops_dir, shifts, telemetry, now)
    sig_friction = _probe_tool_amnesia_friction(ops_dir, telemetry)
    sig_latency, latencies = _probe_continuous_latency_telemetry(telemetry, ops_dir=ops_dir)
    sig_human, human_candidates, founder_interventions = _probe_human_correction_escaped_detection(
        ops_dir, shifts
    )
    sig_ci_latency = _probe_ci_latency_gate(root, ops_dir)
    sig_release_stall = probe_main_ci_red_release_stall(ops_dir)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return ProprioceptionSnapshot(
        timestamp_utc=_iso_utc(now),
        repo_root=str(root),
        elapsed_ms=elapsed_ms,
        signals=[
            sig_role,
            sig_org,
            sig_board,
            sig_friction,
            sig_latency,
            sig_human,
            sig_ci_latency,
            sig_release_stall,
        ],
        latencies=latencies,
        human_correction_candidates=human_candidates,
        founder_interventions_per_shift=founder_interventions,
        raw_counts={
            "shift_cards": len(shifts),
            "active_shifts": sum(1 for c in shifts if _is_active_shift(c)),
            "telemetry_records": len(telemetry),
            "human_candidates": len(human_candidates),
            "latency_operations": len(latencies),
            "ci_latency_pr_jobs": sig_ci_latency.metrics["pr_job_count"],
        },
    )
