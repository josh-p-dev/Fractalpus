"""Read-only Sidebar Tentacle HUD projection module for Fractalpus (`[ZI-2] #7774`).

Projects `.ops/bus_directory.json` and optional shift cards / merge-train state
into a Bucket-A redacted sidebar view of pinned L0/L1 tentacles with rolled-up
L2/L3 child lanes. Pure Python stdlib, strictly read-only, zero mutation of `.ops`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION: str = "1.0"
STATUS_BADGES: tuple[str, ...] = ("working", "waiting", "blocked", "merged")

PINNED_LEVELS: frozenset[str] = frozenset({"L0", "L1"})
CHILD_LEVELS: frozenset[str] = frozenset({"L2", "L3", "SNIPER", "WORKER"})

ROLE_LABELS: dict[str, str] = {
    "l0": "L0 Portfolio Lead",
    "l1": "L1 Domain Lead",
    "l2": "L2 Feature Lead",
    "l3": "L3 Wave Coordinator",
    "sniper": "Sniper Fixer",
    "worker": "Worker Lane",
    "portfolio": "L0 Portfolio Lead",
    "orchestrator": "L0 Orchestrator",
    "domain_lead": "L1 Domain Lead",
    "feature_lead": "L2 Feature Lead",
    "wave_coordinator": "L3 Wave Coordinator",
    "verifier": "Verifier",
    "reviewer": "Reviewer",
    "author": "Author",
    "merge_train": "Merge Train",
    "shepherd": "PR Shepherd",
}

_LEVEL_RANK: dict[str, int] = {
    "L0": 0,
    "L1": 1,
    "L2": 2,
    "L3": 3,
    "SNIPER": 4,
    "WORKER": 5,
}

_BADGE_PRIORITY: dict[str, int] = {
    "merged": 0,
    "waiting": 1,
    "working": 2,
    "blocked": 3,
}

_RETIRED_STATUSES: frozenset[str] = frozenset(
    {"retired", "archived", "closed", "superseded", "decommissioned", "purged"}
)

_MERGED_KEYWORDS: tuple[str, ...] = (
    "merged",
    "landed",
    "complete",
    "completed",
    "done",
    "shipped",
    "passed",
)

_BLOCKED_KEYWORDS: tuple[str, ...] = (
    "blocked",
    "blocker",
    "error",
    "failed",
    "failure",
    "failing",
    "crashed",
    "crash",
    "stalled",
    "stuck",
    "timeout",
    "timed out",
    "red ci",
    "needs-human",
    "needs_human",
    "escalat",
)

_WAITING_KEYWORDS: tuple[str, ...] = (
    "waiting",
    "paused",
    "idle",
    "hold",
    "pending",
    "queued",
    "in-review",
    "in_review",
    "awaiting",
    "review",
    "parked",
)

_UUID_RE: re.Pattern[str] = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_WINDOWS_PATH_RE: re.Pattern[str] = re.compile(r"\b[A-Za-z]:\\(?:[^\s\"'<>|]+)")
_POSIX_HOME_RE: re.Pattern[str] = re.compile(r"/(?:Users|home)/[^\s\"'<>|]+")
_BEARER_RE: re.Pattern[str] = re.compile(r"\bBearer\s+[A-Za-z0-9._\-+/=]+", re.IGNORECASE)
_TOKEN_PREFIX_RE: re.Pattern[str] = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{8,}|ghp_[A-Za-z0-9_]{8,}|gho_[A-Za-z0-9_]{8,}|"
    r"github_pat_[A-Za-z0-9_]{8,}|xox[baprs]-[A-Za-z0-9_\-]{8,})\b"
)
_API_KEY_ASSIGN_RE: re.Pattern[str] = re.compile(
    r"\b(api[_-]?key|token|secret|password)\s*=\s*([^\s,;\"']+)",
    re.IGNORECASE,
)


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _parse_iso_datetime(raw: Any) -> datetime | None:
    text = _clean_str(raw)
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def redact_bucket_a(text: str) -> str:
    """Redact raw UUIDs/CIDs, host paths, and token/secret patterns."""
    if not text:
        return ""
    redacted = _UUID_RE.sub("[redacted-id]", text)
    redacted = _WINDOWS_PATH_RE.sub("[redacted-path]", redacted)
    redacted = _POSIX_HOME_RE.sub("[redacted-path]", redacted)
    redacted = _BEARER_RE.sub("[redacted-secret]", redacted)
    redacted = _TOKEN_PREFIX_RE.sub("[redacted-secret]", redacted)
    redacted = _API_KEY_ASSIGN_RE.sub(lambda m: f"{m.group(1)}=[redacted-secret]", redacted)
    return redacted


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_bucket_a(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return {redact_bucket_a(str(k)): _redact_value(v) for k, v in value.items()}
    return value


def normalize_status_badge(raw_status: str | None) -> str:
    """Normalize a raw status string into one of ``STATUS_BADGES``."""
    text = _clean_str(raw_status).lower()
    if not text:
        return "waiting"
    if text in STATUS_BADGES:
        return text
    if any(token in text for token in _BLOCKED_KEYWORDS):
        return "blocked"
    if any(token in text for token in _MERGED_KEYWORDS):
        return "merged"
    if any(token in text for token in _WAITING_KEYWORDS):
        return "waiting"
    return "working"


def _normalize_level(entry: dict[str, Any]) -> str:
    raw_level = _clean_str(entry.get("level")).upper()
    if raw_level in _LEVEL_RANK:
        return raw_level
    role = _clean_str(entry.get("role") or entry.get("role_key")).lower().lstrip("@")
    slug = _clean_str(entry.get("slug") or entry.get("slot")).lower().lstrip("@")
    for candidate in (role, slug):
        if candidate == "sniper" or candidate.startswith(("sniper-", "sniper_")):
            return "SNIPER"
        for lvl in ("l0", "l1", "l2", "l3", "worker"):
            if candidate == lvl or candidate.startswith((f"{lvl}-", f"{lvl}_")):
                return lvl.upper()
    return raw_level or "WORKER"


def format_role_label(role: str | None, level: str | None = None) -> str:
    """Return a clean human-readable role label."""
    norm_role = _clean_str(role).lower().lstrip("@")
    norm_level = _clean_str(level).lower()
    if norm_role in ROLE_LABELS:
        return redact_bucket_a(ROLE_LABELS[norm_role])
    if norm_role:
        cleaned = redact_bucket_a(norm_role.replace("_", " ").replace("-", " ")).strip().title()
        if norm_level and norm_level.upper() in PINNED_LEVELS | {"L2", "L3"}:
            upper_lvl = norm_level.upper()
            if not cleaned.upper().startswith(upper_lvl):
                return f"{upper_lvl} {cleaned}"
        return cleaned
    if norm_level in ROLE_LABELS:
        return ROLE_LABELS[norm_level]
    if norm_level:
        return redact_bucket_a(norm_level.upper())
    return ROLE_LABELS["worker"]


def is_stale_or_retired(
    entry: dict[str, Any],
    *,
    max_age_seconds: float | None = None,
    now_utc: datetime | None = None,
) -> bool:
    """Return True if an entry is explicitly retired/archived or older than ``max_age_seconds``."""
    if not isinstance(entry, dict):
        return True
    if entry.get("retired") is True or entry.get("archived") is True:
        return True
    for field in ("status", "state", "lifecycle", "phase"):
        if _clean_str(entry.get(field)).lower() in _RETIRED_STATUSES:
            return True
    if max_age_seconds is not None:
        reference_now = _utc_now(now_utc)
        for ts_field in ("updated_at_utc", "updated_at", "last_seen_utc", "last_seen", "timestamp"):
            ts = _parse_iso_datetime(entry.get(ts_field))
            if ts is not None:
                if (reference_now - ts).total_seconds() > max_age_seconds:
                    return True
                break
    return False


def _extract_owned_epics(entry: dict[str, Any]) -> list[str]:
    raw_epics = entry.get("owned_epics")
    if raw_epics is None:
        raw_epics = entry.get("epics")
    epics: list[str] = []
    if isinstance(raw_epics, str):
        cleaned = redact_bucket_a(raw_epics.strip())
        if cleaned:
            epics.append(cleaned)
    elif isinstance(raw_epics, (list, tuple)):
        for item in raw_epics:
            cleaned = redact_bucket_a(_clean_str(item))
            if cleaned and cleaned not in epics:
                epics.append(cleaned)
    for single_field in ("epic", "epic_title", "wave"):
        val = redact_bucket_a(_clean_str(entry.get(single_field)))
        if val and val not in epics:
            epics.append(val)
    return epics


def _extract_slug(entry: dict[str, Any], fallback_key: str = "") -> str:
    for field in ("slug", "slot", "role_key", "role", "name"):
        val = _clean_str(entry.get(field)).lstrip("@")
        if val:
            return redact_bucket_a(val)
    return redact_bucket_a(fallback_key.lstrip("@")) or "unknown-lane"


def _extract_parent_slug(entry: dict[str, Any]) -> str:
    for field in ("parent_slug", "parent_slot", "parent_role", "parent", "owner"):
        val = _clean_str(entry.get(field)).lstrip("@")
        if val:
            return redact_bucket_a(val)
    return ""


def _normalize_entries_from_bus_directory(
    bus_directory: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if not isinstance(bus_directory, dict):
        return []
    entries_obj = bus_directory.get("entries")
    if isinstance(entries_obj, dict):
        result: list[dict[str, Any]] = []
        for key, value in entries_obj.items():
            if isinstance(value, dict):
                merged = dict(value)
                merged.setdefault("role_key", str(key))
                result.append(merged)
        return result
    if isinstance(entries_obj, list):
        return [dict(item) for item in entries_obj if isinstance(item, dict)]
    return []


def _normalize_merge_train(
    merge_train: dict[str, Any] | Sequence[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if merge_train is None:
        return []
    items: list[dict[str, Any]] = []
    if isinstance(merge_train, dict):
        nested = merge_train.get("items") or merge_train.get("prs") or merge_train.get("queue")
        if isinstance(nested, list):
            items = [x for x in nested if isinstance(x, dict)]
        else:
            items = [merge_train]
    elif isinstance(merge_train, Sequence) and not isinstance(merge_train, (str, bytes)):
        items = [x for x in merge_train if isinstance(x, dict)]
    return _redact_value(items)


def _worst_status(statuses: Sequence[str], fallback: str = "working") -> str:
    if not statuses:
        return fallback
    return max(statuses, key=lambda badge: _BADGE_PRIORITY.get(badge, 0))


def build_sidebar_tentacle_hud(
    bus_directory: dict[str, Any] | None = None,
    *,
    shift_cards: Sequence[dict[str, Any]] | None = None,
    merge_train: dict[str, Any] | Sequence[dict[str, Any]] | None = None,
    now_utc: datetime | None = None,
    max_stale_seconds: float | None = None,
) -> dict[str, Any]:
    """Build the redacted Sidebar Tentacle HUD projection dict."""
    now_dt = _utc_now(now_utc)
    raw_entries = _normalize_entries_from_bus_directory(bus_directory)
    if shift_cards:
        for card in shift_cards:
            if isinstance(card, dict):
                raw_entries.append(dict(card))

    pinned_by_slug: dict[str, dict[str, Any]] = {}
    children_all: list[dict[str, Any]] = []
    cid_to_slug: dict[str, str] = {}

    # Pass 1: collect non-stale/non-retired entries and record cid -> slug map for parent linking.
    active_entries: list[tuple[dict[str, Any], str, str]] = []
    filtered_retired_count = 0
    for entry in raw_entries:
        if is_stale_or_retired(entry, max_age_seconds=max_stale_seconds, now_utc=now_dt):
            filtered_retired_count += 1
            continue
        level = _normalize_level(entry)
        slug = _extract_slug(entry, fallback_key=_clean_str(entry.get("role_key")))
        raw_cid = _clean_str(entry.get("conversation_id") or entry.get("cid"))
        if raw_cid and slug:
            cid_to_slug[raw_cid] = slug
        active_entries.append((entry, level, slug))

    # Pass 2: split pinned L0/L1 tentacles from child lanes.
    for entry, level, slug in active_entries:
        status = normalize_status_badge(
            _clean_str(entry.get("status") or entry.get("state") or entry.get("health"))
        )
        role_label = format_role_label(
            _clean_str(entry.get("role") or entry.get("role_key")),
            level,
        )
        owned_epics = _extract_owned_epics(entry)

        if level in PINNED_LEVELS:
            if slug not in pinned_by_slug:
                pinned_by_slug[slug] = {
                    "slug": slug,
                    "level": level,
                    "role_label": role_label,
                    "pinned": True,
                    "status": status,
                    "health": redact_bucket_a(
                        _clean_str(entry.get("health") or status)
                    ),
                    "owned_epics": owned_epics,
                    "child_counts": {
                        "total": 0,
                        "l2": 0,
                        "l3": 0,
                        "working": 0,
                        "waiting": 0,
                        "blocked": 0,
                        "merged": 0,
                    },
                    "children": [],
                }
            else:
                existing = pinned_by_slug[slug]
                existing["status"] = _worst_status([existing["status"], status], existing["status"])
                for epic in owned_epics:
                    if epic not in existing["owned_epics"]:
                        existing["owned_epics"].append(epic)
        else:
            parent_slug = _extract_parent_slug(entry)
            if not parent_slug:
                parent_cid = _clean_str(entry.get("parent_cid"))
                if parent_cid and parent_cid in cid_to_slug:
                    parent_slug = cid_to_slug[parent_cid]
            pr_state = redact_bucket_a(_clean_str(entry.get("pr_state") or entry.get("pr_status")))
            children_all.append(
                {
                    "slug": slug,
                    "level": level,
                    "role_label": role_label,
                    "status": status,
                    "owned_epics": owned_epics,
                    "parent_slug": parent_slug,
                    "pr_state": pr_state,
                }
            )

    # Pass 3: attach children to pinned parents or orphan_lanes.
    orphan_lanes: list[dict[str, Any]] = []
    for child in children_all:
        parent_slug = child["parent_slug"]
        if parent_slug and parent_slug in pinned_by_slug:
            parent = pinned_by_slug[parent_slug]
            parent["children"].append(child)
            counts = parent["child_counts"]
            counts["total"] += 1
            if child["level"] == "L2":
                counts["l2"] += 1
            elif child["level"] == "L3":
                counts["l3"] += 1
            if child["status"] in counts:
                counts[child["status"]] += 1
        else:
            orphan_lanes.append(child)

    pinned_tentacles = sorted(
        pinned_by_slug.values(),
        key=lambda item: (_LEVEL_RANK.get(item["level"], 99), item["slug"].lower()),
    )
    for tentacle in pinned_tentacles:
        tentacle["children"].sort(
            key=lambda c: (_LEVEL_RANK.get(c["level"], 99), c["slug"].lower())
        )
    orphan_lanes.sort(key=lambda c: (_LEVEL_RANK.get(c["level"], 99), c["slug"].lower()))

    normalized_merge_train = _normalize_merge_train(merge_train)

    summary = {
        "pinned_count": len(pinned_tentacles),
        "l0_count": sum(1 for t in pinned_tentacles if t["level"] == "L0"),
        "l1_count": sum(1 for t in pinned_tentacles if t["level"] == "L1"),
        "child_count": sum(t["child_counts"]["total"] for t in pinned_tentacles),
        "orphan_count": len(orphan_lanes),
        "working_count": sum(
            1 for t in pinned_tentacles if t["status"] == "working"
        )
        + sum(1 for c in children_all if c["status"] == "working"),
        "waiting_count": sum(
            1 for t in pinned_tentacles if t["status"] == "waiting"
        )
        + sum(1 for c in children_all if c["status"] == "waiting"),
        "blocked_count": sum(
            1 for t in pinned_tentacles if t["status"] == "blocked"
        )
        + sum(1 for c in children_all if c["status"] == "blocked"),
        "merged_count": sum(
            1 for t in pinned_tentacles if t["status"] == "merged"
        )
        + sum(1 for c in children_all if c["status"] == "merged"),
        "merge_train_count": len(normalized_merge_train),
        "filtered_retired_count": filtered_retired_count,
    }

    hud = {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": _format_utc_iso(now_dt),
        "pinned_tentacles": pinned_tentacles,
        "orphan_lanes": orphan_lanes,
        "summary": summary,
        "merge_train": normalized_merge_train,
    }
    return _redact_value(hud)


def _read_json_fail_open(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def load_sidebar_tentacle_hud(
    ops_dir: Path | str | None = None,
    *,
    max_stale_seconds: float | None = None,
) -> dict[str, Any]:
    """Load `.ops/bus_directory.json` and optional shift cards without mutating `.ops`."""
    base_dir = Path(ops_dir) if ops_dir is not None else Path(".ops")
    bus_directory = _read_json_fail_open(base_dir / "bus_directory.json")
    if not isinstance(bus_directory, dict):
        bus_directory = None

    shift_cards: list[dict[str, Any]] = []
    for filename in ("pcp_card.json", "SHIFT_HANDOFF.json", "DONE.json"):
        data = _read_json_fail_open(base_dir / filename)
        if isinstance(data, dict):
            shift_cards.append(data)

    return build_sidebar_tentacle_hud(
        bus_directory,
        shift_cards=shift_cards or None,
        max_stale_seconds=max_stale_seconds,
    )


def render_sidebar_tentacle_hud(hud: dict[str, Any]) -> str:
    """Render a clean plain-text sidebar summary of the HUD projection."""
    summary = hud.get("summary") if isinstance(hud.get("summary"), dict) else {}
    lines: list[str] = [
        f"Sidebar Tentacle HUD (v{redact_bucket_a(_clean_str(hud.get('schema_version') or SCHEMA_VERSION))})",
        (
            f"Pinned: {summary.get('pinned_count', 0)} "
            f"(L0: {summary.get('l0_count', 0)}, L1: {summary.get('l1_count', 0)}) | "
            f"Children: {summary.get('child_count', 0)} | "
            f"Orphans: {summary.get('orphan_count', 0)}"
        ),
    ]

    pinned = hud.get("pinned_tentacles")
    if isinstance(pinned, list) and pinned:
        lines.append("")
        for tentacle in pinned:
            if not isinstance(tentacle, dict):
                continue
            slug = redact_bucket_a(_clean_str(tentacle.get("slug")))
            level = redact_bucket_a(_clean_str(tentacle.get("level")))
            role_label = redact_bucket_a(_clean_str(tentacle.get("role_label")))
            status = redact_bucket_a(_clean_str(tentacle.get("status")))
            counts = tentacle.get("child_counts") if isinstance(tentacle.get("child_counts"), dict) else {}
            lines.append(
                f"[PIN {level}] {slug} ({role_label}) - {status} | "
                f"children={counts.get('total', 0)} "
                f"(L2={counts.get('l2', 0)}, L3={counts.get('l3', 0)})"
            )
            epics = tentacle.get("owned_epics")
            if isinstance(epics, list) and epics:
                lines.append(f"  epics: {', '.join(redact_bucket_a(str(e)) for e in epics)}")
            children = tentacle.get("children")
            if isinstance(children, list):
                for child in children:
                    if not isinstance(child, dict):
                        continue
                    c_slug = redact_bucket_a(_clean_str(child.get("slug")))
                    c_level = redact_bucket_a(_clean_str(child.get("level")))
                    c_status = redact_bucket_a(_clean_str(child.get("status")))
                    pr_state = redact_bucket_a(_clean_str(child.get("pr_state")))
                    suffix = f" [PR: {pr_state}]" if pr_state else ""
                    lines.append(f"  - [{c_level}] {c_slug}: {c_status}{suffix}")

    orphans = hud.get("orphan_lanes")
    if isinstance(orphans, list) and orphans:
        lines.append("")
        lines.append("Orphan Lanes:")
        for lane in orphans:
            if not isinstance(lane, dict):
                continue
            l_slug = redact_bucket_a(_clean_str(lane.get("slug")))
            l_level = redact_bucket_a(_clean_str(lane.get("level")))
            l_status = redact_bucket_a(_clean_str(lane.get("status")))
            lines.append(f"  - [{l_level}] {l_slug}: {l_status}")

    merge_train = hud.get("merge_train")
    if isinstance(merge_train, list) and merge_train:
        lines.append("")
        lines.append(f"Merge Train: {len(merge_train)} item(s)")

    return "\n".join(lines)


__all__ = [
    "CHILD_LEVELS",
    "PINNED_LEVELS",
    "ROLE_LABELS",
    "SCHEMA_VERSION",
    "STATUS_BADGES",
    "build_sidebar_tentacle_hud",
    "format_role_label",
    "is_stale_or_retired",
    "load_sidebar_tentacle_hud",
    "normalize_status_badge",
    "redact_bucket_a",
    "render_sidebar_tentacle_hud",
]
