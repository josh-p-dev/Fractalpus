"""Read-only multi-agent Control Room stream and plain-English renderer.

Aggregates active shift cards, bus directory bindings, PR/board state snapshots,
and recent alerts/inbox events without ever mutating repository or ``.ops`` state.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import time
from collections.abc import Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.hud.control_room_latency_stream import (
    LatencyHistogramFrame,
    build_control_room_latency_frame,
    persist_control_room_latency_frame,
)
from fractalpus.hud.sidebar_tentacle_hud import (
    load_sidebar_tentacle_hud,
    render_sidebar_tentacle_hud,
)
from fractalpus.hud.world_fabric_hud_bridge import (
    collect_world_fabric_hud_telemetry,
    render_world_fabric_hud_summary,
)
from fractalpus.slash_command_format import format_slash_command
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION: str = "1.0"
HEALTH_BADGES: tuple[str, ...] = ("running", "in-review", "blocked", "needs-human")
UNASSIGNED_EPIC_LABEL: str = "Unassigned / Standalone Waves"

_BADGE_PRIORITY: dict[str, int] = {
    "running": 0,
    "in-review": 1,
    "blocked": 2,
    "needs-human": 3,
}

_LEVEL_RANK: dict[str, int] = {
    "l0": 0,
    "l1": 1,
    "l2": 2,
    "l3": 3,
    "sniper": 4,
    "worker": 5,
}

_ARCHIVED_STATUSES: frozenset[str] = frozenset(
    {"archived", "retired", "closed", "superseded", "decommissioned", "purged"}
)

_NEEDS_HUMAN_KEYWORDS: tuple[str, ...] = (
    "needs-human",
    "needs_human",
    "paused_for_human",
    "awaiting_human",
    "waiting_for_human",
    "human approval",
    "human review required",
    "escalat",
    "payment",
    "billing",
    "login",
    "mfa",
    "captcha",
    "tier b",
    "tier-b",
    "confirm",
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
    "gate failed",
    "red ci",
)

_IN_REVIEW_KEYWORDS: tuple[str, ...] = (
    "in-review",
    "in_review",
    "awaiting_review",
    "awaiting review",
    "waiting_ci",
    "waiting ci",
    "ci_pending",
    "pr_open",
    "pr open",
    "under review",
    "review",
)

_FAILED_CHECK_CONCLUSIONS: frozenset[str] = frozenset(
    {"FAILURE", "ERROR", "TIMED_OUT", "ACTION_REQUIRED", "CANCELLED", "STARTUP_FAILURE"}
)

_UUID_RE: re.Pattern[str] = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

_INTERNAL_JARGON_KEYS: tuple[str, ...] = (
    "cid",
    "parent_cid",
    "hdesk_name",
    "budget_reservation_id",
    "pre_dispatch_binding",
)

_INTERNAL_JARGON_PAIR_RE: re.Pattern[str] = re.compile(
    r"\b(?:cid|parent_cid|hdesk_name|budget_reservation_id|pre_dispatch_binding)\s*=\s*\S+",
    re.IGNORECASE,
)

_INTERNAL_JARGON_WORD_RE: re.Pattern[str] = re.compile(
    r"\b(?:parent_cid|hdesk_name|budget_reservation_id|pre_dispatch_binding)\b",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _redact_uuids(text: str) -> str:
    """Replace raw UUIDs with a readable placeholder and collapse stray whitespace."""
    if not text:
        return ""
    cleaned = _UUID_RE.sub("", text)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\[\s*\]", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip(" -|:,")


def _strip_jargon_and_uuids(text: str) -> str:
    """Strip internal diagnostic tokens and raw UUIDs for plain-English default output."""
    if not text:
        return ""
    cleaned = _INTERNAL_JARGON_PAIR_RE.sub("", text)
    cleaned = _INTERNAL_JARGON_WORD_RE.sub("", cleaned)
    return _redact_uuids(cleaned)


def _resolve_ops_dirs(
    repo_root: Path,
    ops_dirs: Sequence[str | Path] | None = None,
) -> list[Path]:
    """Collect candidate ``.ops`` directories without creating or mutating anything."""
    candidates: list[Path] = [repo_root / ".ops"]
    sibling_ops = repo_root.parent / f"{repo_root.name}-ops"
    if sibling_ops.is_dir():
        candidates.append(sibling_ops)

    if ops_dirs is not None:
        for raw_dir in ops_dirs:
            path = Path(raw_dir)
            if not path.is_absolute():
                path = repo_root / path
            candidates.append(path)

    deduped: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        try:
            key = str(candidate.resolve()).lower()
        except OSError:
            key = str(candidate).lower()
        if key not in seen:
            seen.add(key)
            deduped.append(candidate)
    return deduped


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _read_json_file(path: Path) -> tuple[Any | None, str | None]:
    try:
        raw = path.read_text(encoding="utf-8")
        return json.loads(raw, parse_constant=_reject_non_finite_constant), None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _read_jsonl_file(path: Path) -> tuple[list[dict[str, Any]], str | None]:
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return rows, f"{type(exc).__name__}: {exc}"

    for line_no, line in enumerate(raw.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped, parse_constant=_reject_non_finite_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            errors.append(f"line {line_no}: {type(exc).__name__}: {exc}")
            continue
        if isinstance(parsed, dict):
            rows.append(parsed)
        else:
            errors.append(f"line {line_no}: expected JSON object, got {type(parsed).__name__}")
    err_summary = "; ".join(errors) if errors else None
    return rows, err_summary


def _is_valid_shift_card(path: Path, data: Any) -> bool:
    if path.name.lower().endswith(".staleness.json"):
        return False
    if not isinstance(data, dict):
        return False
    has_cid = bool(_clean_str(data.get("conversation_id")))
    has_slot_and_level = bool(_clean_str(data.get("slot"))) and bool(
        _clean_str(data.get("level"))
    )
    return has_cid or has_slot_and_level


def _is_archived_record(record: dict[str, Any]) -> bool:
    if record.get("archived") is True or record.get("retired") is True:
        return True
    for field in ("status", "state", "lifecycle", "phase"):
        val = _clean_str(record.get(field)).lower()
        if val in _ARCHIVED_STATUSES:
            return True
    return False


def _is_sniper_agent(agent: dict[str, Any]) -> bool:
    level = _clean_str(agent.get("level")).lower()
    slot = _clean_str(agent.get("slot")).lower()
    role = _clean_str(agent.get("role")).lower()
    role_key = _clean_str(agent.get("role_key")).lower().lstrip("@")
    return (
        level == "sniper"
        or slot.startswith("sniper_")
        or role == "sniper"
        or role_key == "sniper"
    )


def _normalize_level(agent: dict[str, Any]) -> str:
    if _is_sniper_agent(agent):
        return "sniper"
    raw = _clean_str(agent.get("level")).lower()
    if raw in _LEVEL_RANK:
        return raw
    role = _clean_str(agent.get("role") or agent.get("role_key")).lower().lstrip("@")
    for token in ("l0", "l1", "l2", "l3", "worker"):
        if role == token or role.startswith((f"{token}-", f"{token}_")):
            return token
    return raw or "worker"


def _level_display_label(level: str) -> str:
    if level == "sniper":
        return "Sniper"
    if level in {"l0", "l1", "l2", "l3"}:
        return level.upper()
    if level:
        return level.replace("_", " ").replace("-", " ").title()
    return "Agent"


def _humanize_slot_or_role(raw: str) -> str:
    cleaned = _strip_jargon_and_uuids(raw).lstrip("@")
    if not cleaned:
        return ""
    return cleaned.replace("_", " ").replace("-", " ").strip().title()


def _extract_agent_title(agent: dict[str, Any]) -> str:
    for field in ("title", "label", "task", "summary", "name", "focus"):
        val = _clean_str(agent.get(field))
        if val:
            return val
    role = _clean_str(agent.get("role") or agent.get("role_key"))
    if role:
        return _humanize_slot_or_role(role)
    slot = _clean_str(agent.get("slot"))
    if slot:
        return _humanize_slot_or_role(slot)
    return f"{_level_display_label(_normalize_level(agent))} Lane"


def _normalize_pr_items(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        for key in ("prs", "pull_requests", "items", "entries"):
            nested = raw.get(key)
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, dict)]
        if "number" in raw or "title" in raw:
            return [raw]
    return []


def _normalize_board_items(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        for key in ("issues", "items", "epics", "cards", "entries"):
            nested = raw.get(key)
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, dict)]
        if "number" in raw or "title" in raw or "epic" in raw:
            return [raw]
    return []


def _fetch_live_gh_prs(repo_root: Path) -> tuple[list[dict[str, Any]], str | None]:
    cmd = [
        "gh",
        "pr",
        "list",
        "--json",
        "number,title,headRefName,state,url,reviewDecision,statusCheckRollup",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"{type(exc).__name__}: {exc}"

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return [], detail
    if not proc.stdout.strip():
        return [], None
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return [], f"JSONDecodeError: {exc}"
    return _normalize_pr_items(parsed), None


def _normalize_alert(raw: dict[str, Any], source: str) -> dict[str, Any]:
    message = _clean_str(
        raw.get("message")
        or raw.get("body")
        or raw.get("text")
        or raw.get("summary")
        or raw.get("title")
    )
    severity = _clean_str(raw.get("severity") or raw.get("level") or "info").lower()
    category = _clean_str(raw.get("category") or raw.get("type") or raw.get("kind")).lower()
    timestamp = _clean_str(
        raw.get("timestamp_utc") or raw.get("timestamp") or raw.get("created_at") or raw.get("ts")
    )
    return {
        "id": _clean_str(raw.get("id") or raw.get("alert_id") or raw.get("message_id")),
        "severity": severity or "info",
        "category": category or "event",
        "message": message,
        "conversation_id": _clean_str(
            raw.get("conversation_id") or raw.get("target_cid") or raw.get("from_cid")
        ),
        "slot": _clean_str(raw.get("slot") or raw.get("target_slot") or raw.get("from_slot")),
        "role": _clean_str(raw.get("role") or raw.get("to") or raw.get("from")),
        "epic": _clean_str(raw.get("epic") or raw.get("epic_title") or raw.get("wave")),
        "timestamp_utc": timestamp or _utc_now_iso(),
        "source": source,
    }


def _classify_alert_badge(alert: dict[str, Any]) -> str | None:
    haystack = " ".join(
        [
            _clean_str(alert.get("severity")),
            _clean_str(alert.get("category")),
            _clean_str(alert.get("message")),
        ]
    ).lower()
    if any(token in haystack for token in _NEEDS_HUMAN_KEYWORDS):
        return "needs-human"
    if alert.get("severity") in {"error", "critical", "fatal", "blocker"} or any(
        token in haystack for token in _BLOCKED_KEYWORDS
    ):
        return "blocked"
    if any(token in haystack for token in _IN_REVIEW_KEYWORDS):
        return "in-review"
    return None


def _pr_has_failed_check(pr: dict[str, Any]) -> bool:
    rollup = pr.get("statusCheckRollup")
    if not isinstance(rollup, list):
        return False
    for check in rollup:
        if not isinstance(check, dict):
            continue
        conclusion = _clean_str(check.get("conclusion") or check.get("state")).upper()
        if conclusion in _FAILED_CHECK_CONCLUSIONS:
            return True
    return False


def _compute_agent_badge(
    agent: dict[str, Any],
    linked_prs: list[dict[str, Any]],
    linked_alerts: list[dict[str, Any]],
) -> tuple[str, str]:
    """Return ``(badge, reason)`` using the exact 4 canonical human health badges."""
    if agent.get("needs_human") is True:
        return "needs-human", _clean_str(agent.get("reason") or "Paused for human input")
    if agent.get("blocked") is True:
        return "blocked", _clean_str(agent.get("reason") or "Work is blocked")

    explicit_fields = [
        _clean_str(agent.get("health")),
        _clean_str(agent.get("status")),
        _clean_str(agent.get("state")),
        _clean_str(agent.get("reason")),
        _clean_str(agent.get("note")),
    ]
    haystack = " ".join(field for field in explicit_fields if field).lower()

    if any(token in haystack for token in _NEEDS_HUMAN_KEYWORDS):
        return "needs-human", _clean_str(agent.get("reason") or agent.get("status") or "Needs human attention")

    for alert in linked_alerts:
        if _classify_alert_badge(alert) == "needs-human":
            return "needs-human", _clean_str(alert.get("message") or "Escalation alert requires human input")

    if any(token in haystack for token in _BLOCKED_KEYWORDS):
        return "blocked", _clean_str(agent.get("reason") or agent.get("status") or "Blocked")

    for alert in linked_alerts:
        if _classify_alert_badge(alert) == "blocked":
            return "blocked", _clean_str(alert.get("message") or "Blocked by alert")

    for pr in linked_prs:
        if _clean_str(pr.get("state")).upper() == "OPEN" and _pr_has_failed_check(pr):
            pr_num = pr.get("number")
            label = f"PR #{pr_num} has failing checks" if pr_num else "Open PR has failing checks"
            return "blocked", label

    if any(token in haystack for token in _IN_REVIEW_KEYWORDS):
        return "in-review", _clean_str(agent.get("reason") or agent.get("status") or "Waiting on review")

    open_prs = [pr for pr in linked_prs if _clean_str(pr.get("state")).upper() in {"OPEN", ""}]
    if open_prs:
        pr_num = open_prs[0].get("number")
        label = f"PR #{pr_num} open for review" if pr_num else "PR open for review"
        return "in-review", label

    return "running", _clean_str(agent.get("reason") or agent.get("status") or "Active")


def _max_badge(badges: Sequence[str]) -> str:
    if not badges:
        return "running"
    return max(badges, key=lambda badge: _BADGE_PRIORITY.get(badge, 0))


def _match_agent_prs(agent: dict[str, Any], prs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    agent_branch = _clean_str(agent.get("branch") or agent.get("head_branch")).lower()
    agent_pr = agent.get("pr_number") or agent.get("pr")
    agent_slot = _clean_str(agent.get("slot")).lower()
    agent_issue = agent.get("issue_number") or agent.get("issue")

    for pr in prs:
        pr_num = pr.get("number")
        pr_branch = _clean_str(pr.get("headRefName") or pr.get("branch")).lower()
        pr_title = _clean_str(pr.get("title")).lower()

        if (
            (
                agent_pr is not None
                and pr_num is not None
                and str(agent_pr).lstrip("#") == str(pr_num).lstrip("#")
            )
            or (
                agent_branch
                and pr_branch
                and (agent_branch == pr_branch or agent_branch in pr_branch)
            )
            or (agent_slot and pr_branch and agent_slot in pr_branch)
            or (agent_issue is not None and f"#{str(agent_issue).lstrip('#')}" in pr_title)
        ):
            matched.append(pr)
    return matched


def _match_agent_alerts(agent: dict[str, Any], alerts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cid = _clean_str(agent.get("conversation_id"))
    slot = _clean_str(agent.get("slot")).lower()
    role = _clean_str(agent.get("role") or agent.get("role_key")).lower().lstrip("@")
    matched: list[dict[str, Any]] = []
    for alert in alerts:
        a_cid = _clean_str(alert.get("conversation_id"))
        a_slot = _clean_str(alert.get("slot")).lower()
        a_role = _clean_str(alert.get("role")).lower().lstrip("@")
        if (
            (cid and a_cid and cid == a_cid)
            or (slot and a_slot and slot == a_slot)
            or (role and a_role and role == a_role)
        ):
            matched.append(alert)
    return matched


def _merge_agent_record(target: dict[str, Any], incoming: dict[str, Any]) -> None:
    for key, value in incoming.items():
        if value is None or value == "":
            continue
        if key == "diagnostics" and isinstance(value, dict):
            existing_diag = target.setdefault("diagnostics", {})
            if isinstance(existing_diag, dict):
                for dk, dv in value.items():
                    if dv not in (None, "") and dk not in existing_diag:
                        existing_diag[dk] = dv
            continue
        if key not in target or target[key] in (None, ""):
            target[key] = value


def _extract_diagnostics(record: dict[str, Any]) -> dict[str, Any]:
    diag: dict[str, Any] = {}
    for key in _INTERNAL_JARGON_KEYS:
        if key in record and record[key] not in (None, ""):
            diag[key] = record[key]
    for extra in ("worktree", "model", "pid", "done_sentinel"):
        if extra in record and record[extra] not in (None, ""):
            diag[extra] = record[extra]
    return diag


def _extract_epic_name(agent: dict[str, Any], board_items: list[dict[str, Any]]) -> str:
    for field in ("epic_title", "epic_name", "epic", "wave_title", "wave"):
        val = _clean_str(agent.get(field))
        if val:
            return val
    issue_ref = agent.get("issue_number") or agent.get("issue") or agent.get("epic_id")
    if issue_ref is not None:
        ref_str = str(issue_ref).lstrip("#")
        for item in board_items:
            item_num = str(item.get("number") or item.get("id") or "").lstrip("#")
            if item_num and item_num == ref_str:
                epic_title = _clean_str(item.get("epic") or item.get("title"))
                if epic_title:
                    return epic_title
    return ""


def collect_control_room_snapshot(
    repo_root: str | Path = ".",
    *,
    ops_dirs: Sequence[str | Path] | None = None,
    include_archived: bool = False,
    include_live_gh: bool = False,
    pr_snapshot: list[dict[str, Any]] | dict[str, Any] | None = None,
    board_snapshot: list[dict[str, Any]] | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect a strictly read-only hierarchical snapshot of active multi-agent waves."""
    root = Path(repo_root)
    resolved_ops_dirs = _resolve_ops_dirs(root, ops_dirs=ops_dirs)
    timestamp_utc = _utc_now_iso()

    sources: dict[str, dict[str, Any]] = {
        "shift_cards": {"status": "missing", "count": 0, "paths": [], "errors": []},
        "bus_directory": {"status": "missing", "count": 0, "paths": [], "errors": []},
        "pr_snapshot": {"status": "missing", "count": 0, "paths": [], "errors": []},
        "board_snapshot": {"status": "missing", "count": 0, "paths": [], "errors": []},
        "alerts": {"status": "missing", "count": 0, "paths": [], "errors": []},
    }

    raw_agents_by_key: dict[str, dict[str, Any]] = {}
    cid_to_key: dict[str, str] = {}
    slot_to_key: dict[str, str] = {}

    def _register_agent(record: dict[str, Any], *, source_path: str) -> None:
        cid = _clean_str(record.get("conversation_id"))
        slot = _clean_str(record.get("slot"))
        existing_key = ""
        if cid and cid in cid_to_key:
            existing_key = cid_to_key[cid]
        elif slot and slot in slot_to_key:
            existing_key = slot_to_key[slot]

        if existing_key:
            target = raw_agents_by_key[existing_key]
            _merge_agent_record(target, record)
            if cid:
                cid_to_key[cid] = existing_key
            if slot:
                slot_to_key[slot] = existing_key
            if source_path and source_path not in target.get("source_paths", []):
                target.setdefault("source_paths", []).append(source_path)
            return

        key = cid or (f"slot:{slot}" if slot else f"anon:{len(raw_agents_by_key) + 1}")
        record_copy = dict(record)
        record_copy["key"] = key
        record_copy["source_paths"] = [source_path] if source_path else []
        raw_agents_by_key[key] = record_copy
        if cid:
            cid_to_key[cid] = key
        if slot:
            slot_to_key[slot] = key

    # 1. Active shift cards
    for ops_dir in resolved_ops_dirs:
        shifts_dir = ops_dir / "shifts"
        if not shifts_dir.is_dir():
            continue
        sources["shift_cards"]["paths"].append(str(shifts_dir))
        for card_path in sorted(shifts_dir.glob("*.json")):
            if card_path.name.lower().endswith(".staleness.json"):
                continue
            data, err = _read_json_file(card_path)
            if err is not None:
                sources["shift_cards"]["errors"].append(f"{card_path.name}: {err}")
                continue
            if not _is_valid_shift_card(card_path, data):
                continue
            assert isinstance(data, dict)
            sentinel_raw = _clean_str(data.get("done_sentinel"))
            sentinel_exists = False
            if sentinel_raw:
                sentinel_path = Path(sentinel_raw)
                if not sentinel_path.is_absolute():
                    sentinel_path = root / sentinel_path
                sentinel_exists = sentinel_path.exists()
            record = dict(data)
            record["conversation_id"] = _clean_str(data.get("conversation_id"))
            record["parent_cid"] = _clean_str(data.get("parent_cid"))
            record["slot"] = _clean_str(data.get("slot"))
            record["role"] = _clean_str(data.get("role"))
            record["level"] = _clean_str(data.get("level"))
            record["branch"] = _clean_str(data.get("branch") or data.get("git_branch"))
            record["done_sentinel_exists"] = sentinel_exists
            record["is_archived"] = _is_archived_record(data)
            record["diagnostics"] = _extract_diagnostics(data)
            _register_agent(record, source_path=str(card_path))
            sources["shift_cards"]["count"] += 1
        sources["shift_cards"]["status"] = "available"

    # 2. Bus directory bindings
    for ops_dir in resolved_ops_dirs:
        bus_dir_path = ops_dir / "bus_directory.json"
        if not bus_dir_path.is_file():
            continue
        sources["bus_directory"]["paths"].append(str(bus_dir_path))
        data, err = _read_json_file(bus_dir_path)
        if err is not None:
            sources["bus_directory"]["errors"].append(f"{bus_dir_path.name}: {err}")
            sources["bus_directory"]["status"] = "error"
            continue
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, dict):
            sources["bus_directory"]["status"] = "available"
            continue
        for role_key, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            record = dict(entry)
            record["role_key"] = _clean_str(role_key)
            record["conversation_id"] = _clean_str(entry.get("conversation_id"))
            record["parent_cid"] = _clean_str(entry.get("parent_cid"))
            record["slot"] = _clean_str(entry.get("slot"))
            record["role"] = _clean_str(entry.get("role") or role_key.lstrip("@"))
            record["level"] = _clean_str(entry.get("level"))
            record["branch"] = _clean_str(entry.get("branch") or entry.get("git_branch"))
            record["is_archived"] = _is_archived_record(entry)
            record["diagnostics"] = _extract_diagnostics(entry)
            _register_agent(record, source_path=str(bus_dir_path))
            sources["bus_directory"]["count"] += 1
        sources["bus_directory"]["status"] = "available"

    # 3. PR & board snapshots
    prs: list[dict[str, Any]] = []
    if pr_snapshot is not None:
        prs.extend(_normalize_pr_items(pr_snapshot))
        sources["pr_snapshot"]["status"] = "available"
        sources["pr_snapshot"]["paths"].append("argument:pr_snapshot")
    for ops_dir in resolved_ops_dirs:
        pr_path = ops_dir / "pr_snapshot.json"
        if pr_path.is_file():
            sources["pr_snapshot"]["paths"].append(str(pr_path))
            data, err = _read_json_file(pr_path)
            if err is not None:
                sources["pr_snapshot"]["errors"].append(f"{pr_path.name}: {err}")
            else:
                prs.extend(_normalize_pr_items(data))
                sources["pr_snapshot"]["status"] = "available"
    if include_live_gh:
        gh_prs, gh_err = _fetch_live_gh_prs(root)
        sources["pr_snapshot"]["paths"].append("live:gh pr list")
        if gh_err is not None:
            sources["pr_snapshot"]["errors"].append(f"gh: {gh_err}")
            if sources["pr_snapshot"]["status"] == "missing":
                sources["pr_snapshot"]["status"] = "error"
        else:
            prs.extend(gh_prs)
            sources["pr_snapshot"]["status"] = "available"
    sources["pr_snapshot"]["count"] = len(prs)

    board_items: list[dict[str, Any]] = []
    if board_snapshot is not None:
        board_items.extend(_normalize_board_items(board_snapshot))
        sources["board_snapshot"]["status"] = "available"
        sources["board_snapshot"]["paths"].append("argument:board_snapshot")
    for ops_dir in resolved_ops_dirs:
        board_path = ops_dir / "board_snapshot.json"
        if board_path.is_file():
            sources["board_snapshot"]["paths"].append(str(board_path))
            data, err = _read_json_file(board_path)
            if err is not None:
                sources["board_snapshot"]["errors"].append(f"{board_path.name}: {err}")
            else:
                board_items.extend(_normalize_board_items(data))
                sources["board_snapshot"]["status"] = "available"
    sources["board_snapshot"]["count"] = len(board_items)

    # 4. Recent alerts & bus inbox
    alerts: list[dict[str, Any]] = []
    for ops_dir in resolved_ops_dirs:
        for alert_name in ("alerts.jsonl", "control_room_alerts.jsonl"):
            alert_path = ops_dir / alert_name
            if not alert_path.is_file():
                continue
            sources["alerts"]["paths"].append(str(alert_path))
            rows, err = _read_jsonl_file(alert_path)
            if err is not None:
                sources["alerts"]["errors"].append(f"{alert_path.name}: {err}")
            if rows or err is None:
                for row in rows:
                    alerts.append(_normalize_alert(row, source=str(alert_path)))
                sources["alerts"]["status"] = "available"

        inbox_dir = ops_dir / "bus_inbox"
        if inbox_dir.is_dir():
            sources["alerts"]["paths"].append(str(inbox_dir))
            for msg_path in sorted(inbox_dir.iterdir()):
                if not msg_path.is_file() or msg_path.name.lower().endswith(".lock"):
                    continue
                suffix = msg_path.suffix.lower()
                if suffix == ".json":
                    data, err = _read_json_file(msg_path)
                    if err is not None:
                        sources["alerts"]["errors"].append(f"{msg_path.name}: {err}")
                        continue
                    if isinstance(data, dict):
                        alerts.append(_normalize_alert(data, source=str(msg_path)))
                    elif isinstance(data, list):
                        for item in data:
                            if isinstance(item, dict):
                                alerts.append(_normalize_alert(item, source=str(msg_path)))
                    sources["alerts"]["status"] = "available"
                elif suffix == ".jsonl":
                    rows, err = _read_jsonl_file(msg_path)
                    if err is not None:
                        sources["alerts"]["errors"].append(f"{msg_path.name}: {err}")
                    if rows or err is None:
                        for row in rows:
                            alerts.append(_normalize_alert(row, source=str(msg_path)))
                        sources["alerts"]["status"] = "available"
    sources["alerts"]["count"] = len(alerts)

    # Filter archived cards unless include_archived=True or needed for active parent hierarchy.
    active_keys = {
        key for key, agent in raw_agents_by_key.items() if not agent.get("is_archived")
    }
    if include_archived:
        kept_keys = set(raw_agents_by_key.keys())
    else:
        kept_keys = set(active_keys)
        # Retain archived ancestors of active agents so parent hierarchy stays intact.
        changed = True
        while changed:
            changed = False
            for key in list(kept_keys):
                parent_cid = _clean_str(raw_agents_by_key[key].get("parent_cid"))
                if parent_cid and parent_cid in cid_to_key:
                    parent_key = cid_to_key[parent_cid]
                    if parent_key not in kept_keys:
                        kept_keys.add(parent_key)
                        changed = True

    # Build enriched agent nodes.
    nodes_by_key: dict[str, dict[str, Any]] = {}
    for key in sorted(kept_keys):
        raw = raw_agents_by_key[key]
        level = _normalize_level(raw)
        is_sniper = _is_sniper_agent(raw)
        linked_prs = _match_agent_prs(raw, prs)
        linked_alerts = _match_agent_alerts(raw, alerts)
        badge, reason = _compute_agent_badge(raw, linked_prs, linked_alerts)
        epic_name = _extract_epic_name(raw, board_items)

        node: dict[str, Any] = {
            "key": key,
            "conversation_id": _clean_str(raw.get("conversation_id")),
            "parent_cid": _clean_str(raw.get("parent_cid")),
            "slot": _clean_str(raw.get("slot")),
            "role": _clean_str(raw.get("role") or raw.get("role_key")).lstrip("@"),
            "role_key": _clean_str(raw.get("role_key")),
            "level": level,
            "level_label": _level_display_label(level),
            "is_sniper": is_sniper,
            "is_archived": bool(raw.get("is_archived")),
            "display_title": _extract_agent_title(raw),
            "epic": epic_name,
            "badge": badge,
            "badge_reason": reason,
            "raw_status": _clean_str(raw.get("status") or raw.get("state") or raw.get("health")),
            "branch": _clean_str(raw.get("branch")),
            "done_sentinel_exists": bool(raw.get("done_sentinel_exists", False)),
            "prs": [
                {
                    "number": pr.get("number"),
                    "title": _clean_str(pr.get("title")),
                    "state": _clean_str(pr.get("state")),
                    "url": _clean_str(pr.get("url")),
                    "headRefName": _clean_str(pr.get("headRefName") or pr.get("branch")),
                    "reviewDecision": _clean_str(pr.get("reviewDecision")),
                }
                for pr in linked_prs
            ],
            "alerts": linked_alerts,
            "source_paths": list(raw.get("source_paths", [])),
            "diagnostics": dict(raw.get("diagnostics", {})),
            "children": [],
        }
        nodes_by_key[key] = node

    # Inherit epic name from parent chain when missing.
    def _resolve_epic(key: str, visited: set[str] | None = None) -> str:
        node = nodes_by_key[key]
        if node["epic"]:
            return node["epic"]
        seen = set() if visited is None else visited
        if key in seen:
            return ""
        seen.add(key)
        parent_cid = node["parent_cid"]
        if parent_cid and parent_cid in cid_to_key:
            parent_key = cid_to_key[parent_cid]
            if parent_key in nodes_by_key:
                inherited = _resolve_epic(parent_key, seen)
                if inherited:
                    node["epic"] = inherited
                    return inherited
        return ""

    for key, node in nodes_by_key.items():
        if not _resolve_epic(key):
            node["epic"] = UNASSIGNED_EPIC_LABEL

    # Build hierarchical forest grouped by Epic.
    epic_order: list[str] = []
    epic_buckets: dict[str, list[dict[str, Any]]] = {}
    for node in nodes_by_key.values():
        epic_name = node["epic"] or UNASSIGNED_EPIC_LABEL
        if epic_name not in epic_buckets:
            epic_buckets[epic_name] = []
            epic_order.append(epic_name)
        epic_buckets[epic_name].append(node)

    # Put named epics first, unassigned last.
    epic_order.sort(key=lambda name: (name == UNASSIGNED_EPIC_LABEL, name.lower()))

    epics: list[dict[str, Any]] = []
    for epic_name in epic_order:
        bucket = epic_buckets[epic_name]
        bucket_cids = {
            node["conversation_id"]: node for node in bucket if node["conversation_id"]
        }
        roots: list[dict[str, Any]] = []
        for node in bucket:
            parent_cid = node["parent_cid"]
            parent_node = bucket_cids.get(parent_cid) if parent_cid else None
            if parent_node is not None and parent_node is not node:
                parent_node["children"].append(node)
            else:
                roots.append(node)

        def _sort_tree(nodes: list[dict[str, Any]]) -> None:
            nodes.sort(
                key=lambda item: (
                    _LEVEL_RANK.get(item["level"], 99),
                    item["display_title"].lower(),
                )
            )
            for item in nodes:
                _sort_tree(item["children"])

        _sort_tree(roots)

        epic_badges = {badge: 0 for badge in HEALTH_BADGES}
        for node in bucket:
            epic_badges[node["badge"]] = epic_badges.get(node["badge"], 0) + 1
        rolled_badge = _max_badge([node["badge"] for node in bucket])
        epics.append(
            {
                "name": epic_name,
                "badge": rolled_badge,
                "agent_count": len(bucket),
                "badge_counts": epic_badges,
                "agents": roots,
            }
        )

    badge_counts = {badge: 0 for badge in HEALTH_BADGES}
    for node in nodes_by_key.values():
        badge_counts[node["badge"]] = badge_counts.get(node["badge"], 0) + 1

    overall_badge = _max_badge([node["badge"] for node in nodes_by_key.values()])
    sniper_count = sum(1 for node in nodes_by_key.values() if node["is_sniper"])

    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": timestamp_utc,
        "repo_root": str(root),
        "ops_dirs": [str(path) for path in resolved_ops_dirs],
        "sources": sources,
        "summary": {
            "overall_badge": overall_badge,
            "total_epics": len(epics),
            "total_agents": len(nodes_by_key),
            "sniper_lanes": sniper_count,
            "open_prs": sum(
                1 for pr in prs if _clean_str(pr.get("state")).upper() in {"OPEN", ""}
            ),
            "total_alerts": len(alerts),
            "badge_counts": badge_counts,
        },
        "epics": epics,
        "agents": list(nodes_by_key.values()),
        "prs": prs,
        "board_items": board_items,
        "alerts": alerts,
    }


def _iter_tree_agents(nodes: Sequence[dict[str, Any]], depth: int = 0) -> Iterator[tuple[dict[str, Any], int]]:
    for node in nodes:
        yield node, depth
        children = node.get("children") or []
        if children:
            yield from _iter_tree_agents(children, depth + 1)


def _events_from_snapshot(snapshot: dict[str, Any]) -> Iterator[dict[str, Any]]:
    if not isinstance(snapshot, dict):
        raise TypeError(f"snapshot must be a dict, got {type(snapshot).__name__}")
    schema_version = snapshot.get("schema_version", SCHEMA_VERSION)
    timestamp_utc = snapshot.get("timestamp_utc") or _utc_now_iso()

    yield {
        "schema_version": schema_version,
        "event_type": "control_room.summary",
        "timestamp_utc": timestamp_utc,
        "payload": dict(snapshot.get("summary", {})),
    }

    for epic in snapshot.get("epics", []):
        yield {
            "schema_version": schema_version,
            "event_type": "control_room.epic",
            "timestamp_utc": timestamp_utc,
            "payload": {
                "name": epic.get("name", UNASSIGNED_EPIC_LABEL),
                "badge": epic.get("badge", "running"),
                "agent_count": epic.get("agent_count", 0),
                "badge_counts": dict(epic.get("badge_counts", {})),
            },
        }
        for node, depth in _iter_tree_agents(epic.get("agents", [])):
            yield {
                "schema_version": schema_version,
                "event_type": "control_room.agent",
                "timestamp_utc": timestamp_utc,
                "payload": {
                    "epic": epic.get("name", UNASSIGNED_EPIC_LABEL),
                    "depth": depth,
                    "display_title": node.get("display_title", ""),
                    "level": node.get("level", ""),
                    "level_label": node.get("level_label", ""),
                    "is_sniper": bool(node.get("is_sniper", False)),
                    "badge": node.get("badge", "running"),
                    "badge_reason": node.get("badge_reason", ""),
                    "branch": node.get("branch", ""),
                    "slot": node.get("slot", ""),
                    "conversation_id": node.get("conversation_id", ""),
                    "parent_cid": node.get("parent_cid", ""),
                    "prs": list(node.get("prs", [])),
                },
            }

    for alert in snapshot.get("alerts", []):
        yield {
            "schema_version": schema_version,
            "event_type": "control_room.alert",
            "timestamp_utc": alert.get("timestamp_utc") or timestamp_utc,
            "payload": {
                "severity": alert.get("severity", "info"),
                "category": alert.get("category", "event"),
                "message": alert.get("message", ""),
                "epic": alert.get("epic", ""),
                "source": alert.get("source", ""),
            },
        }


def stream_control_room_events(
    repo_root: str | Path = ".",
    *,
    ops_dirs: Sequence[str | Path] | None = None,
    include_archived: bool = False,
    include_live_gh: bool = False,
    pr_snapshot: list[dict[str, Any]] | dict[str, Any] | None = None,
    board_snapshot: list[dict[str, Any]] | dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield normalized JSONL-ready Control Room event dicts."""
    snapshot = collect_control_room_snapshot(
        repo_root,
        ops_dirs=ops_dirs,
        include_archived=include_archived,
        include_live_gh=include_live_gh,
        pr_snapshot=pr_snapshot,
        board_snapshot=board_snapshot,
    )
    yield from _events_from_snapshot(snapshot)


def format_control_room_jsonl(snapshot: dict[str, Any]) -> str:
    """Serialize a Control Room snapshot into newline-delimited JSON events."""
    return "\n".join(
        json.dumps(event, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        for event in _events_from_snapshot(snapshot)
    )


def emit_control_room_jsonl(repo_root: str | Path = ".", **kwargs: Any) -> str:
    """Collect a Control Room snapshot and return its JSONL stream string."""
    snapshot = collect_control_room_snapshot(repo_root, **kwargs)
    return format_control_room_jsonl(snapshot)


def _format_action_hints(summary: dict[str, Any]) -> list[str]:
    badge_counts = summary.get("badge_counts", {})
    status_cmd = format_slash_command("status")
    ship_cmd = format_slash_command("ship")
    ambition_cmd = format_slash_command("ambitionmaxx")

    hints: list[str] = []
    if badge_counts.get("needs-human", 0) > 0:
        hints.append(
            f"Items paused for you: check details with {status_cmd} and confirm the pending action."
        )
    if badge_counts.get("blocked", 0) > 0:
        hints.append(
            f"Blocked lanes detected: inspect blockers with {status_cmd} before shipping."
        )
    if badge_counts.get("in-review", 0) > 0:
        hints.append(
            f"Open reviews waiting: wrap up and land green work with {ship_cmd}."
        )
    if not hints:
        hints.append(
            f"All visible lanes look healthy: run {status_cmd} anytime or push further with {ambition_cmd}."
        )
    return hints


def render_control_room_plain_english(
    snapshot: dict[str, Any],
    *,
    verbose: bool = False,
    progressive_detail: bool = False,
) -> str:
    """Render a human-readable plain-English Control Room view.

    Default mode strips raw UUIDs and internal diagnostic jargon. Opt in with
    ``verbose=True`` or ``progressive_detail=True`` to inspect full IDs, branch
    names, slots, and raw source metadata.
    """
    show_detail = bool(verbose or progressive_detail)
    summary = snapshot.get("summary", {})
    badge_counts = summary.get("badge_counts", {})
    overall_badge = summary.get("overall_badge", "running")

    def _clean_text(value: str) -> str:
        return value if show_detail else _strip_jargon_and_uuids(value)

    lines: list[str] = [
        f"Control Room [{overall_badge}]",
        (
            f"Active waves: {summary.get('total_epics', 0)} | "
            f"Lanes: {summary.get('total_agents', 0)} "
            f"(running: {badge_counts.get('running', 0)}, "
            f"in-review: {badge_counts.get('in-review', 0)}, "
            f"blocked: {badge_counts.get('blocked', 0)}, "
            f"needs-human: {badge_counts.get('needs-human', 0)})"
        ),
    ]

    if summary.get("sniper_lanes", 0):
        lines.append(f"Sniper fast-path lanes: {summary['sniper_lanes']}")

    epics = snapshot.get("epics", [])
    if not epics:
        lines.append("")
        lines.append("No active multi-agent waves found right now.")
    else:
        for epic in epics:
            epic_name = _clean_text(_clean_str(epic.get("name")) or UNASSIGNED_EPIC_LABEL)
            if not epic_name:
                epic_name = UNASSIGNED_EPIC_LABEL
            lines.append("")
            lines.append(
                f"Epic: {epic_name} [{epic.get('badge', 'running')}] ({epic.get('agent_count', 0)} lane(s))"
            )
            for node, depth in _iter_tree_agents(epic.get("agents", [])):
                indent = "  " * (depth + 1)
                level_label = node.get("level_label") or "Lane"
                title = _clean_text(_clean_str(node.get("display_title")) or f"{level_label} lane")
                badge = node.get("badge", "running")
                reason = _clean_text(_clean_str(node.get("badge_reason")))
                line = f"{indent}- [{badge}] {level_label}: {title}"
                if reason and reason.lower() not in {"active", "running", "ok"}:
                    line += f" — {reason}"
                lines.append(line)

                for pr in node.get("prs", []):
                    pr_num = pr.get("number")
                    pr_title = _clean_text(_clean_str(pr.get("title")))
                    pr_url = _clean_str(pr.get("url"))
                    pr_label = f"PR #{pr_num}" if pr_num else "PR"
                    if pr_title:
                        pr_label += f": {pr_title}"
                    if pr_url:
                        pr_label += f" ({pr_url})"
                    lines.append(f"{indent}  {pr_label}")

                if show_detail:
                    details: list[str] = []
                    if node.get("conversation_id"):
                        details.append(f"cid={node['conversation_id']}")
                    if node.get("parent_cid"):
                        details.append(f"parent_cid={node['parent_cid']}")
                    if node.get("slot"):
                        details.append(f"slot={node['slot']}")
                    if node.get("branch"):
                        details.append(f"branch={node['branch']}")
                    if node.get("source_paths"):
                        details.append(f"source={', '.join(node['source_paths'])}")
                    for dk, dv in sorted((node.get("diagnostics") or {}).items()):
                        if dk not in {"cid", "parent_cid"} and dv not in (None, ""):
                            details.append(f"{dk}={dv}")
                    if details:
                        lines.append(f"{indent}  detail: {' | '.join(details)}")

    alerts = snapshot.get("alerts", [])
    if alerts:
        lines.append("")
        lines.append("Recent alerts & updates:")
        for alert in alerts:
            msg = _clean_text(_clean_str(alert.get("message")))
            if not msg:
                continue
            badge = _classify_alert_badge(alert) or "info"
            lines.append(f"  - [{badge}] {msg}")

    if show_detail:
        sources = snapshot.get("sources", {})
        lines.append("")
        lines.append("Sources (progressive detail):")
        for name, meta in sources.items():
            lines.append(
                f"  - {name}: {meta.get('status', 'missing')} (count={meta.get('count', 0)})"
            )

    lines.append("")
    lines.append("Next steps:")
    for hint in _format_action_hints(summary):
        lines.append(f"  - {hint}")

    rendered = "\n".join(lines)
    if not show_detail:
        rendered = _INTERNAL_JARGON_PAIR_RE.sub("", rendered)
        rendered = _INTERNAL_JARGON_WORD_RE.sub("", rendered)
        rendered = _UUID_RE.sub("", rendered)
    return rendered


def render_control_room_view(
    repo_root_or_snapshot: str | Path | dict[str, Any] = ".",
    *,
    verbose: bool = False,
    progressive_detail: bool = False,
    **kwargs: Any,
) -> str:
    """Render the Control Room view from either a repository path or an existing snapshot."""
    if isinstance(repo_root_or_snapshot, dict):
        snapshot = repo_root_or_snapshot
    else:
        snapshot = collect_control_room_snapshot(repo_root_or_snapshot, **kwargs)
    return render_control_room_plain_english(
        snapshot,
        verbose=verbose,
        progressive_detail=progressive_detail,
    )


_STRIPPED_PIXEL_KEYS: frozenset[str] = frozenset(
    {
        "png_bytes",
        "rgb_bytes",
        "png_b64",
        "rgb_b64",
        "frame_bytes",
        "raw_pixels",
    }
)

_PRESERVED_SEAT_KEYS: tuple[str, ...] = (
    "seat_id",
    "status",
    "privacy_local_only",
    "readiness_state",
    "recovery_actions",
    "gear",
    "cache_hit_rate",
    "latency_ms",
    "timestamp_utc",
)

_HOME_PATH_RE: re.Pattern[str] = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\\/\s\"']+|/Users/[^/\s\"']+|/home/[^/\s\"']+)"
)

_SECRET_TOKEN_RE: re.Pattern[str] = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{10,}|Bearer\s+[A-Za-z0-9._\-]{8,})",
    re.IGNORECASE,
)


def _redact_telemetry_string(text: str) -> str:
    redacted = _HOME_PATH_RE.sub("<LOCAL_HOME>", text)
    return _SECRET_TOKEN_RE.sub("<REDACTED_SECRET>", redacted)


def _sanitize_telemetry_value(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    if isinstance(value, str):
        return _redact_telemetry_string(value)
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if str(k) in _STRIPPED_PIXEL_KEYS:
                continue
            if isinstance(v, (bytes, bytearray, memoryview)):
                continue
            cleaned[k] = _sanitize_telemetry_value(v)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_telemetry_value(item)
            for item in value
            if not isinstance(item, (bytes, bytearray, memoryview))
        ]
    return value


def sanitize_seat_telemetry(payload: dict[str, Any]) -> dict[str, Any]:
    """Sanitize per-seat mosaic telemetry for outward control-room streaming.

    Preserves seat status/privacy/readiness fields while stripping raw pixel/image
    payloads and redacting local home paths and secret-like tokens.
    """
    sanitized: dict[str, Any] = {}
    for key in _PRESERVED_SEAT_KEYS:
        if key in payload:
            raw_val = payload[key]
            if isinstance(raw_val, (bytes, bytearray, memoryview)):
                continue
            sanitized[key] = _sanitize_telemetry_value(raw_val)

    for key, raw_val in payload.items():
        if key in _PRESERVED_SEAT_KEYS or key in _STRIPPED_PIXEL_KEYS:
            continue
        if isinstance(raw_val, (bytes, bytearray, memoryview)):
            continue
        sanitized[key] = _sanitize_telemetry_value(raw_val)
    return sanitized


def format_seat_telemetry_events(
    seats: Sequence[dict[str, Any]],
    *,
    event_type: str = "seat_telemetry",
) -> list[dict[str, Any]]:
    """Format sanitized per-seat telemetry payloads into control-room stream events."""
    events: list[dict[str, Any]] = []
    for seat in seats:
        if not isinstance(seat, dict):
            continue
        events.append(
            {
                "type": event_type,
                "schema_version": SCHEMA_VERSION,
                **sanitize_seat_telemetry(seat),
            }
        )
    return events


_WINDOWS_DRIVE_PATH_RE: re.Pattern[str] = re.compile(
    r"[A-Za-z]:\\[^\s\"'<>|]+"
)

_POSIX_HOME_PATH_RE: re.Pattern[str] = re.compile(
    r"(?:/Users/|/home/)[^\s\"'<>|]+"
)


def _redact_bucket_a(text: str) -> str:
    """Redact Bucket-A items: host paths, secrets, internal jargon, and raw UUIDs."""
    if not text:
        return ""
    cleaned = _WINDOWS_DRIVE_PATH_RE.sub("", text)
    cleaned = _POSIX_HOME_PATH_RE.sub("", cleaned)
    cleaned = _SECRET_TOKEN_RE.sub("", cleaned)
    cleaned = _INTERNAL_JARGON_PAIR_RE.sub("", cleaned)
    cleaned = _INTERNAL_JARGON_WORD_RE.sub("", cleaned)
    cleaned = _UUID_RE.sub("", cleaned)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\[\s*\]", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip(" -|:,")


def _parse_iso_timestamp(value: Any) -> float | None:
    """Parse an ISO-8601 string or epoch number into UTC epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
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
    return dt.timestamp()


def _format_freshness_label(age_seconds: float | None) -> str:
    if age_seconds is None:
        return "unknown"
    age = max(0.0, age_seconds)
    if age < 5.0:
        return "just now"
    if age < 60.0:
        return f"{round(age)}s ago"
    if age < 3600.0:
        return f"{round(age / 60.0)}m ago"
    if age < 86400.0:
        return f"{round(age / 3600.0)}h ago"
    return f"{round(age / 86400.0)}d ago"


def _to_float_rate(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(num):
        return None
    if num > 1.0 and num <= 100.0:
        return num / 100.0
    if num < 0.0:
        return 0.0
    if num > 1.0:
        return 1.0
    return num


def _to_nonneg_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        num = int(float(value))
    except (TypeError, ValueError):
        return 0
    return max(0, num)


def _cached_read_json(
    path: Path,
    cache: dict[str, tuple[int, int, Any]] | None,
) -> tuple[Any | None, float | None]:
    """Read JSON using an optional ``(mtime_ns, size)`` cache. Returns ``(data, mtime_sec)``."""
    try:
        st = path.stat()
    except OSError:
        return None, None
    key = str(path)
    mtime_ns = st.st_mtime_ns
    size = st.st_size
    mtime_sec = st.st_mtime
    if cache is not None:
        cached = cache.get(key)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return cached[2], mtime_sec
    data, err = _read_json_file(path)
    if err is not None:
        return None, mtime_sec
    if cache is not None:
        cache[key] = (mtime_ns, size, data)
    return data, mtime_sec


def _find_first_ops_json(
    ops_dirs: Sequence[Path],
    filenames: Sequence[str],
    cache: dict[str, tuple[int, int, Any]] | None,
) -> tuple[Any | None, float | None]:
    for ops_dir in ops_dirs:
        for name in filenames:
            candidate = ops_dir / name
            if candidate.is_file():
                data, mtime_sec = _cached_read_json(candidate, cache)
                if data is not None:
                    return data, mtime_sec
    return None, None


def _summarize_world_state(
    ops_dirs: Sequence[Path],
    explicit: dict[str, Any] | None,
    cache: dict[str, tuple[int, int, Any]] | None,
    now_ts: float,
) -> dict[str, Any]:
    raw: Any = explicit
    mtime_sec: float | None = None
    if raw is None:
        raw, mtime_sec = _find_first_ops_json(
            ops_dirs,
            ("world_state.json", "world_state_fabric.json", "fabric_state.json"),
            cache,
        )
    if not isinstance(raw, dict):
        return {
            "status": "unavailable",
            "freshness_seconds": None,
            "freshness_label": "unknown",
            "cache_hit_rate": None,
        }

    ts = (
        _parse_iso_timestamp(raw.get("updated_at"))
        or _parse_iso_timestamp(raw.get("timestamp_utc"))
        or _parse_iso_timestamp(raw.get("ts"))
        or mtime_sec
    )
    age_seconds = max(0.0, now_ts - ts) if ts is not None else None
    freshness_label = _format_freshness_label(age_seconds)

    rate = _to_float_rate(raw.get("cache_hit_rate"))
    if rate is None:
        hits = raw.get("cache_hits")
        misses = raw.get("cache_misses")
        if hits is not None and misses is not None:
            h = _to_nonneg_int(hits)
            m = _to_nonneg_int(misses)
            total = h + m
            if total > 0:
                rate = h / total

    return {
        "status": _redact_bucket_a(_clean_str(raw.get("status")) or "live"),
        "freshness_seconds": round(age_seconds, 2) if age_seconds is not None else None,
        "freshness_label": freshness_label,
        "cache_hit_rate": round(rate, 4) if rate is not None else None,
    }


def _summarize_smartscript_ledger(
    ops_dirs: Sequence[Path],
    explicit: dict[str, Any] | None,
    cache: dict[str, tuple[int, int, Any]] | None,
) -> dict[str, Any]:
    raw: Any = explicit
    if raw is None:
        raw, _ = _find_first_ops_json(
            ops_dirs,
            ("capability_ledger.json", "smartscript_ledger.json"),
            cache,
        )
    if not isinstance(raw, dict):
        return {
            "status": "unavailable",
            "hit_rate": None,
            "zero_cost_hits": 0,
            "total_calls": 0,
        }

    rate = _to_float_rate(raw.get("zero_dollar_hit_rate"))
    if rate is None:
        rate = _to_float_rate(raw.get("hit_rate"))

    hits = _to_nonneg_int(
        raw.get("zero_cost_hits")
        if raw.get("zero_cost_hits") is not None
        else (raw.get("effective") if raw.get("effective") is not None else raw.get("hits"))
    )
    total = _to_nonneg_int(
        raw.get("total_calls")
        if raw.get("total_calls") is not None
        else (raw.get("invoked") if raw.get("invoked") is not None else raw.get("total"))
    )
    if rate is None and total > 0:
        rate = min(1.0, hits / total)

    return {
        "status": _redact_bucket_a(_clean_str(raw.get("status")) or "live"),
        "hit_rate": round(rate, 4) if rate is not None else None,
        "zero_cost_hits": hits,
        "total_calls": total,
    }


def _summarize_leases(
    ops_dirs: Sequence[Path],
    explicit: dict[str, Any] | list[Any] | None,
    cache: dict[str, tuple[int, int, Any]] | None,
) -> dict[str, Any]:
    raw: Any = explicit
    if raw is None:
        raw, _ = _find_first_ops_json(
            ops_dirs,
            ("ghost_hands_leases.json", "hdesk_leases.json", "chrome_leases.json"),
            cache,
        )
    if raw is None:
        return {
            "status": "unavailable",
            "active_total": 0,
            "desktop_count": 0,
            "browser_count": 0,
            "summary": "0 active",
        }

    items: list[dict[str, Any]] = []
    if isinstance(raw, list):
        items = [x for x in raw if isinstance(x, dict)]
    elif isinstance(raw, dict):
        for key in ("leases", "active_leases", "items", "entries"):
            nested = raw.get(key)
            if isinstance(nested, list):
                items = [x for x in nested if isinstance(x, dict)]
                break

    desktop_count = 0
    browser_count = 0
    other_count = 0
    inactive_states = {"released", "expired", "closed", "inactive", "revoked"}
    for item in items:
        state = _clean_str(item.get("status") or item.get("state") or "active").lower()
        if state in inactive_states:
            continue
        kind = _clean_str(item.get("kind") or item.get("type") or item.get("surface")).lower()
        if kind in {"desktop", "hdesk", "virtual_desktop", "window"}:
            desktop_count += 1
        elif kind in {"browser", "chrome", "tab", "cdp", "page"}:
            browser_count += 1
        elif item.get("hdesk_name") or item.get("desktop_id"):
            desktop_count += 1
        elif item.get("tab_id") or item.get("browser_id") or item.get("cdp_port"):
            browser_count += 1
        else:
            other_count += 1

    active_total = desktop_count + browser_count + other_count
    if active_total == 0:
        summary = "0 active"
    else:
        parts: list[str] = []
        if desktop_count:
            parts.append(f"{desktop_count} desktop")
        if browser_count:
            parts.append(f"{browser_count} browser")
        if other_count:
            parts.append(f"{other_count} other")
        summary = f"{active_total} active ({', '.join(parts)})" if parts else f"{active_total} active"

    return {
        "status": "live",
        "active_total": active_total,
        "desktop_count": desktop_count,
        "browser_count": browser_count,
        "summary": _redact_bucket_a(summary),
    }


def _summarize_tentacles(summary: dict[str, Any]) -> str:
    waves = _to_nonneg_int(summary.get("total_epics"))
    lanes = _to_nonneg_int(summary.get("total_agents"))
    badge_counts = summary.get("badge_counts") if isinstance(summary.get("badge_counts"), dict) else {}
    running = _to_nonneg_int(badge_counts.get("running"))
    in_review = _to_nonneg_int(badge_counts.get("in-review"))
    blocked = _to_nonneg_int(badge_counts.get("blocked"))
    needs_human = _to_nonneg_int(badge_counts.get("needs-human"))

    parts: list[str] = []
    if running:
        parts.append(f"{running} running")
    if in_review:
        parts.append(f"{in_review} in review")
    if blocked:
        parts.append(f"{blocked} blocked")
    if needs_human:
        parts.append(f"{needs_human} needs human")

    wave_word = "wave" if waves == 1 else "waves"
    lane_word = "lane" if lanes == 1 else "lanes"
    base = f"{waves} {wave_word}, {lanes} {lane_word}"
    if parts:
        return _redact_bucket_a(f"{base} ({', '.join(parts)})")
    return _redact_bucket_a(base)


def _compute_ops_dir_signature(ops_dirs: Sequence[Path]) -> tuple[tuple[str, int, int], ...]:
    """Compute a lightweight stat signature over snapshot-relevant ``.ops/`` files."""
    sig: list[tuple[str, int, int]] = []
    for ops_dir in ops_dirs:
        if not ops_dir.is_dir():
            continue
        for name in (
            "bus_directory.json",
            "pr_snapshot.json",
            "board_snapshot.json",
            "alerts.jsonl",
            "pcp_card.json",
            "SHIFT_HANDOFF.json",
            "DONE.json",
        ):
            p = ops_dir / name
            try:
                st = p.stat()
                sig.append((str(p), st.st_mtime_ns, st.st_size))
            except OSError:
                continue
        shifts_dir = ops_dir / "shifts"
        if shifts_dir.is_dir():
            try:
                dir_st = shifts_dir.stat()
                sig.append((str(shifts_dir), dir_st.st_mtime_ns, dir_st.st_size))
                for entry in sorted(shifts_dir.glob("*.json")):
                    try:
                        est = entry.stat()
                        sig.append((str(entry), est.st_mtime_ns, est.st_size))
                    except OSError:
                        continue
            except OSError:
                continue
    return tuple(sig)


def build_mission_control_frame(
    repo_root: str | Path = ".",
    *,
    ops_dirs: Sequence[str | Path] | None = None,
    snapshot: dict[str, Any] | None = None,
    sidebar_hud: dict[str, Any] | None = None,
    world_state: dict[str, Any] | None = None,
    smartscript_ledger: dict[str, Any] | None = None,
    leases: dict[str, Any] | list[Any] | None = None,
    grounding_cache: Any = None,
    coherence_validator: Any = None,
    fabric_snapshot: dict[str, Any] | None = None,
    latency_samples: Sequence[float] | None = None,
    backpressure_state: dict[str, Any] | None = None,
    frame_index: int = 0,
    _cache: dict[str, tuple[int, int, Any]] | None = None,
) -> dict[str, Any]:
    """Build a single Bucket-A-safe plain-English Mission Control frame dict."""
    root = Path(repo_root)
    resolved_ops_dirs = _resolve_ops_dirs(root, ops_dirs=ops_dirs)
    now_ts = time.time()

    if snapshot is None:
        snapshot = collect_control_room_snapshot(root, ops_dirs=ops_dirs)
    if sidebar_hud is None:
        primary_ops_dir = resolved_ops_dirs[0] if resolved_ops_dirs else root / ".ops"
        sidebar_hud = load_sidebar_tentacle_hud(primary_ops_dir)

    summary = snapshot.get("summary") if isinstance(snapshot.get("summary"), dict) else {}
    overall_badge = _redact_bucket_a(_clean_str(summary.get("overall_badge")) or "running")
    tentacles_summary = _summarize_tentacles(summary)
    fabric = _summarize_world_state(resolved_ops_dirs, world_state, _cache, now_ts)
    smartscript = _summarize_smartscript_ledger(resolved_ops_dirs, smartscript_ledger, _cache)
    lease_info = _summarize_leases(resolved_ops_dirs, leases, _cache)
    world_fabric_telemetry = collect_world_fabric_hud_telemetry(
        root,
        ops_dirs=ops_dirs,
        grounding_cache=grounding_cache,
        coherence_validator=coherence_validator,
        fabric_snapshot=fabric_snapshot if fabric_snapshot is not None else world_state,
        _cache=_cache,
    )
    latency_frame = build_control_room_latency_frame(
        samples=latency_samples,
        backpressure_state=backpressure_state,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "frame_index": int(frame_index),
        "timestamp_utc": _utc_now_iso(),
        "overall_badge": overall_badge,
        "tentacles_summary": tentacles_summary,
        "sidebar_hud": sidebar_hud,
        "world_state_fabric": fabric,
        "world_fabric_telemetry": world_fabric_telemetry,
        "smartscript_ledger": smartscript,
        "leases": lease_info,
        "latency_histogram": latency_frame.to_dict(),
    }


def render_mission_control_frame(frame: dict[str, Any]) -> str:
    """Render a Mission Control frame into concise, zero-jargon plain English."""
    badge = _redact_bucket_a(_clean_str(frame.get("overall_badge")) or "running")
    frame_idx = frame.get("frame_index", 0)
    tentacles = _redact_bucket_a(_clean_str(frame.get("tentacles_summary")) or "0 waves, 0 lanes")

    fabric = frame.get("world_state_fabric") if isinstance(frame.get("world_state_fabric"), dict) else {}
    freshness = _redact_bucket_a(_clean_str(fabric.get("freshness_label")) or "unknown")
    fabric_rate = fabric.get("cache_hit_rate")
    fabric_hit_str = f"{fabric_rate * 100:.0f}%" if isinstance(fabric_rate, (int, float)) else "n/a"

    ss = frame.get("smartscript_ledger") if isinstance(frame.get("smartscript_ledger"), dict) else {}
    ss_rate = ss.get("hit_rate")
    ss_hit_str = f"{ss_rate * 100:.0f}%" if isinstance(ss_rate, (int, float)) else "n/a"

    leases = frame.get("leases") if isinstance(frame.get("leases"), dict) else {}
    leases_summary = _redact_bucket_a(_clean_str(leases.get("summary")) or "0 active")

    lines = [
        f"Mission Control Frame #{frame_idx} [{badge}]",
        f"Active tentacles: {tentacles}",
        f"World-State Fabric: {freshness} | cache hit rate: {fabric_hit_str}",
        f"$0 SmartScript hit rate: {ss_hit_str}",
        f"Active desktop/browser leases: {leases_summary}",
    ]
    fabric_telemetry = frame.get("world_fabric_telemetry")
    if isinstance(fabric_telemetry, dict):
        lines.append(render_world_fabric_hud_summary(fabric_telemetry))
    sidebar_hud = frame.get("sidebar_hud")
    if isinstance(sidebar_hud, dict):
        sidebar_text = render_sidebar_tentacle_hud(sidebar_hud)
        if sidebar_text:
            lines.append(sidebar_text)
    return _redact_bucket_a("\n".join(lines))


class ControlRoomFrameStreamer:
    """Stateful Mission Control frame streamer with stat/mtime-aware caching."""

    def __init__(
        self,
        repo_root: str | Path = ".",
        *,
        ops_dirs: Sequence[str | Path] | None = None,
        world_state: dict[str, Any] | None = None,
        smartscript_ledger: dict[str, Any] | None = None,
        leases: dict[str, Any] | list[Any] | None = None,
        grounding_cache: Any = None,
        coherence_validator: Any = None,
    ) -> None:
        self._repo_root = Path(repo_root)
        self._ops_dirs = ops_dirs
        self._resolved_ops_dirs = _resolve_ops_dirs(self._repo_root, ops_dirs=ops_dirs)
        self._world_state = world_state
        self._smartscript_ledger = smartscript_ledger
        self._leases = leases
        self._grounding_cache = grounding_cache
        self._coherence_validator = coherence_validator
        self._json_cache: dict[str, tuple[int, int, Any]] = {}
        self._snapshot_sig: tuple[tuple[str, int, int], ...] | None = None
        self._snapshot_cache: dict[str, Any] | None = None
        self._sidebar_hud_cache: dict[str, Any] | None = None
        self._frame_index = 0

    def next_frame(self) -> dict[str, Any]:
        sig = _compute_ops_dir_signature(self._resolved_ops_dirs)
        if self._snapshot_cache is None or self._snapshot_sig != sig:
            self._snapshot_cache = collect_control_room_snapshot(
                self._repo_root, ops_dirs=self._ops_dirs
            )
            primary_ops_dir = (
                self._resolved_ops_dirs[0] if self._resolved_ops_dirs else self._repo_root / ".ops"
            )
            self._sidebar_hud_cache = load_sidebar_tentacle_hud(primary_ops_dir)
            self._snapshot_sig = sig
        frame = build_mission_control_frame(
            self._repo_root,
            ops_dirs=self._ops_dirs,
            snapshot=self._snapshot_cache,
            sidebar_hud=self._sidebar_hud_cache,
            world_state=self._world_state,
            smartscript_ledger=self._smartscript_ledger,
            leases=self._leases,
            grounding_cache=self._grounding_cache,
            coherence_validator=self._coherence_validator,
            frame_index=self._frame_index,
            _cache=self._json_cache,
        )
        self._frame_index += 1
        return frame

    def stream_frames(self, count: int = 1) -> Iterator[dict[str, Any]]:
        for _ in range(max(0, int(count))):
            yield self.next_frame()


def stream_mission_control_frames(
    repo_root: str | Path = ".",
    *,
    count: int = 1,
    ops_dirs: Sequence[str | Path] | None = None,
    world_state: dict[str, Any] | None = None,
    smartscript_ledger: dict[str, Any] | None = None,
    leases: dict[str, Any] | list[Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream ``count`` Bucket-A-safe Mission Control frames using mtime caching."""
    streamer = ControlRoomFrameStreamer(
        repo_root,
        ops_dirs=ops_dirs,
        world_state=world_state,
        smartscript_ledger=smartscript_ledger,
        leases=leases,
    )
    yield from streamer.stream_frames(count=count)


__all__ = [
    "HEALTH_BADGES",
    "SCHEMA_VERSION",
    "UNASSIGNED_EPIC_LABEL",
    "ControlRoomFrameStreamer",
    "LatencyHistogramFrame",
    "build_control_room_latency_frame",
    "build_mission_control_frame",
    "collect_control_room_snapshot",
    "emit_control_room_jsonl",
    "format_control_room_jsonl",
    "format_seat_telemetry_events",
    "load_sidebar_tentacle_hud",
    "persist_control_room_latency_frame",
    "render_control_room_plain_english",
    "render_control_room_view",
    "render_mission_control_frame",
    "render_sidebar_tentacle_hud",
    "sanitize_seat_telemetry",
    "stream_control_room_events",
    "stream_mission_control_frames",
]
