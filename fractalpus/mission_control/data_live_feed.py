"""Live mission feed scrubbing, formatting, and delta streaming."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from .data_collectors import _extract_bus_entries
from .data_helpers import (
    _MAX_READ_BYTES,
    LIVE_FEED_SCHEMA_VERSION,
    _normalize_level,
    _prefer_local_ops_dir,
    _resolve_repo_root,
    _safe_finite_float,
    _safe_nonneg_int,
    _utc_now_iso,
)

_UUID_RE = re.compile(
    r"(?<![0-9a-fA-F])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?![0-9a-fA-F])"
)
_CID_RE = re.compile(
    r"(?i)\b(?:conversation_id|parent_cid|parent_id|cid)\s*[:=]\s*[A-Za-z0-9._-]+"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}")
_JWT_TOKEN_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]{8,})?\b"
)
_SECRET_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{6,}|gh[pousr]_[A-Za-z0-9_]{6,}|github_pat_[A-Za-z0-9_]{6,}"
    r"|xox[baprs]-[A-Za-z0-9-]{6,}|AIza[0-9A-Za-z_-]{8,})\b"
)
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|]+")
_POSIX_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:Users|home)/[^\s\"'<>|]+")
_TILDE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])~/[^\s\"'<>|]+")
_WHITESPACE_RE = re.compile(r"\s+")

_LEVEL_LABELS = {
    "L0": "Portfolio lead",
    "L1": "Domain lead",
    "L2": "Feature coordinator",
    "L3": "Builder",
}


def scrub_live_feed_text(text: Any) -> str:
    """Scrub secrets, tokens, and local filesystem paths from live-feed text."""
    if text is None:
        return ""
    value = str(text)
    if not value:
        return ""
    value = _BEARER_TOKEN_RE.sub("<redacted-token>", value)
    value = _JWT_TOKEN_RE.sub("<redacted-token>", value)
    value = _SECRET_PREFIX_RE.sub("<redacted-token>", value)
    value = _WIN_PATH_RE.sub("<local-path>", value)
    value = _POSIX_HOME_PATH_RE.sub("<local-path>", value)
    value = _TILDE_PATH_RE.sub("<local-path>", value)
    return value


def scrub_live_feed_payload(payload: Any) -> Any:
    """Recursively scrub all strings inside dicts, lists, and tuples."""
    if isinstance(payload, str):
        return scrub_live_feed_text(payload)
    if isinstance(payload, dict):
        return {
            (scrub_live_feed_text(k) if isinstance(k, str) else k): scrub_live_feed_payload(v)
            for k, v in payload.items()
        }
    if isinstance(payload, list):
        return [scrub_live_feed_payload(item) for item in payload]
    if isinstance(payload, tuple):
        return tuple(scrub_live_feed_payload(item) for item in payload)
    return payload


def _clean_headline_fragment(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    text = _UUID_RE.sub("", text)
    text = _CID_RE.sub("", text)
    text = _WHITESPACE_RE.sub(" ", text).strip(" _-:;,.|")
    return text


def format_plain_english_event(category: str, payload: dict[str, Any]) -> str:
    """Translate a live-feed event into a crisp, zero-jargon plain-English sentence."""
    cat = str(category or "").strip().lower()
    data = payload if isinstance(payload, dict) else {}

    if cat == "agent":
        level = _normalize_level(data.get("level") or data.get("tier"))
        actor = _LEVEL_LABELS.get(level, "Team member")
        title = _clean_headline_fragment(data.get("title") or data.get("name") or data.get("role"))
        raw_status = str(data.get("status") or data.get("state") or "").strip().lower()
        if raw_status in {"active", "running", "in_progress", "working"}:
            verb = "is actively working"
        elif raw_status in {"completed", "done", "finished", "succeeded"}:
            verb = "finished work"
        elif raw_status in {"paused", "waiting", "idle", "queued"}:
            verb = "is waiting"
        elif raw_status in {"failed", "error", "blocked"}:
            verb = "needs attention"
        else:
            verb = "checked in"
        if title and title.lower() not in {"agent", "unknown", level.lower()}:
            headline = f"{actor} {verb} on {title}."
        else:
            headline = f"{actor} {verb}."
    elif cat == "epic":
        title = _clean_headline_fragment(data.get("title") or data.get("name") or data.get("epic"))
        raw_status = str(data.get("status") or data.get("state") or "active").strip().lower()
        if raw_status in {"starved", "needs_attention", "stalled", "blocked"}:
            status_phrase = "needs more ready work"
        elif raw_status in {"completed", "done", "closed"}:
            status_phrase = "is complete"
        elif raw_status in {"healthy", "active", "in_progress", "running"}:
            status_phrase = "is moving forward"
        else:
            status_phrase = f"is {raw_status.replace('_', ' ')}"
        if title:
            headline = f"Goal area '{title}' {status_phrase}."
        else:
            headline = f"Goal area {status_phrase}."
    elif cat == "s0_speedup":
        name = _clean_headline_fragment(
            data.get("name")
            or data.get("script")
            or data.get("pack")
            or data.get("capability")
            or data.get("action")
            or data.get("tool")
        )
        duration_ms = data.get("duration_ms") or data.get("elapsed_ms")
        dur_part = ""
        dur_num = _safe_finite_float(duration_ms)
        if dur_num is not None and dur_num >= 0:
            dur_part = f" in {dur_num:.0f} ms"
        if name:
            headline = f"Zero-cost local automation '{name}' completed{dur_part} at $0."
        else:
            headline = f"Zero-cost local automation completed{dur_part} at $0."
    elif cat == "ghost_hands":
        surface = _clean_headline_fragment(data.get("surface") or data.get("backend") or "browser").lower() or "browser"
        tier_b_paused = bool(data.get("tier_b_paused"))
        control = str(data.get("take_control_status") or "").strip().lower()
        if tier_b_paused:
            headline = f"Ghost Hands paused a {surface} seat for human confirmation."
        elif control == "human_control":
            headline = f"Human took control of a Ghost Hands {surface} seat."
        else:
            headline = f"Ghost Hands is running autonomously on a {surface} seat."
    elif cat == "summary":
        agents = _safe_nonneg_int(data.get("agents"))
        epics = _safe_nonneg_int(data.get("epics"))
        s0 = _safe_nonneg_int(data.get("s0_speedups"))
        gh = _safe_nonneg_int(data.get("ghost_hands_seats"))
        headline = (
            f"Live mission status: {agents} active agent(s), {epics} goal area(s), "
            f"{s0} zero-cost speedup(s), and {gh} Ghost Hands seat(s)."
        )
    else:
        detail = _clean_headline_fragment(data.get("summary") or data.get("message") or data.get("title"))
        headline = f"Mission update: {detail}." if detail else "Mission update recorded."

    headline = _UUID_RE.sub("", headline)
    headline = _CID_RE.sub("", headline)
    headline = _WHITESPACE_RE.sub(" ", headline).strip()
    return scrub_live_feed_text(headline)


class LiveMissionFeed:
    """Thread-safe, <50ms incremental live-feed collector with zero subprocesses."""

    def __init__(self, repo_root: Path | str | None = None) -> None:
        self._repo_root = _resolve_repo_root(repo_root)
        self._ops_dir = _prefer_local_ops_dir(self._repo_root)
        ops_str = str(self._ops_dir)
        self._ops_dir_str = ops_str
        self._bus_dir_str = os.path.join(ops_str, "bus")
        self._shifts_dir_str = os.path.join(ops_str, "shifts")
        self._bus_directory_str = os.path.join(ops_str, "bus_directory.json")
        self._lanes_dir_str = os.path.join(ops_str, "lanes")
        self._mega_epics_str = os.path.join(ops_str, "mega_epics_cache.json")
        self._board_audit_str = os.path.join(ops_str, "board_audit_cache.json")
        self._cap_ledger_str = os.path.join(ops_str, "capability_ledger.jsonl")
        self._ss_receipts_str = os.path.join(ops_str, "smartscripts", "exec_receipts.jsonl")
        self._lease_dir_strs = (
            os.path.join(ops_str, "leases"),
            os.path.join(ops_str, "ghost_hands", "leases"),
            os.path.join(ops_str, "ghost_hands"),
        )
        self._lock = threading.RLock()
        self._seq = 0
        self._events: list[dict[str, Any]] = []
        self._file_cache: dict[str, tuple[int, int, Any]] = {}
        self._jsonl_cursors: dict[str, tuple[int, int]] = {}
        self._agents_state: dict[str, dict[str, Any]] = {}
        self._epics_state: dict[str, dict[str, Any]] = {}
        self._gh_seats_state: dict[str, dict[str, Any]] = {}
        self._s0_speedup_count = 0
        self._cached_summary_key: tuple[int, int, int, int] | None = None
        self._cached_summary_text: str = ""

    @property
    def latest_seq(self) -> int:
        with self._lock:
            return self._seq

    def _emit_event(self, category: str, details: dict[str, Any]) -> None:
        self._seq += 1
        scrubbed_details = scrub_live_feed_payload(details)
        headline = format_plain_english_event(category, scrubbed_details)
        self._events.append(
            {
                "seq": self._seq,
                "timestamp_utc": _utc_now_iso(),
                "category": category,
                "headline": headline,
                "details": scrubbed_details,
            }
        )

    def _read_json_cached(
        self,
        path: Path | str,
        *,
        stat_result: os.stat_result | None = None,
    ) -> tuple[Any | None, bool]:
        """Return ``(parsed_data, changed)`` using an ``(mtime_ns, size)`` cache."""
        key = path if isinstance(path, str) else str(path)
        if stat_result is None:
            try:
                st = os.stat(key)
            except OSError:
                self._file_cache.pop(key, None)
                return None, False
        else:
            st = stat_result
        size = st.st_size
        if size > _MAX_READ_BYTES:
            return None, False
        mtime_ns = st.st_mtime_ns
        cached = self._file_cache.get(key)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return cached[2], False
        try:
            with open(key, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None, False
        self._file_cache[key] = (mtime_ns, size, data)
        return data, True

    def _read_jsonl_incremental(self, path: Path | str) -> list[dict[str, Any]]:
        """Read only newly appended JSONL rows using a byte-offset cursor."""
        key = path if isinstance(path, str) else str(path)
        try:
            st = os.stat(key)
        except OSError:
            self._jsonl_cursors.pop(key, None)
            return []
        size = st.st_size
        if size == 0:
            self._jsonl_cursors[key] = (0, 0)
            return []
        prev_size, prev_offset = self._jsonl_cursors.get(key, (0, 0))
        if size == prev_offset and size == prev_size:
            return []
        offset = 0 if size < prev_offset else prev_offset
        if offset >= size:
            return []
        rows: list[dict[str, Any]] = []
        try:
            with open(key, "rb") as fh:
                fh.seek(offset)
                raw = fh.read(size - offset)
        except OSError:
            return []
        if not raw:
            return []
        last_nl = raw.rfind(b"\n")
        if last_nl != -1:
            chunk = raw[: last_nl + 1]
            new_offset = offset + last_nl + 1
        else:
            chunk = raw
            new_offset = offset + len(raw)
        self._jsonl_cursors[key] = (size, new_offset)
        for raw_line in chunk.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
        return rows

    def _iter_changed_json(
        self,
        directory: str,
        *,
        skip_suffix: str | None = None,
    ) -> list[tuple[str, Any]]:
        """Scan ``directory`` with zero-extra-syscall ``os.scandir`` + ``follow_symlinks=False``.

        Returns ``[(stem, parsed_data), ...]`` ONLY for newly added or modified JSON files.
        Unchanged files whose ``(st_mtime_ns, st_size)`` match ``_file_cache`` are skipped
        without allocating ``Path`` objects or reading file contents.
        """
        changed_items: list[tuple[str, Any]] = []
        file_cache = self._file_cache
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    name = entry.name
                    if not name.endswith(".json"):
                        continue
                    if skip_suffix and name.endswith(skip_suffix):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    size = st.st_size
                    if size > _MAX_READ_BYTES:
                        continue
                    key = entry.path
                    mtime_ns = st.st_mtime_ns
                    cached = file_cache.get(key)
                    if cached is not None and cached[0] == mtime_ns and cached[1] == size:
                        continue
                    try:
                        with open(key, encoding="utf-8") as fh:
                            data = json.load(fh)
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    file_cache[key] = (mtime_ns, size, data)
                    changed_items.append((name[:-5], data))
        except OSError:
            return []
        return changed_items

    def _upsert_agent(self, agent_id: str, item: dict[str, Any]) -> None:
        level = _normalize_level(item.get("level") or item.get("tier"))
        status = str(item.get("status") or item.get("state") or "unknown").strip()
        title = str(item.get("title") or item.get("name") or item.get("role") or item.get("slot") or "").strip()
        role = str(item.get("role") or item.get("slot") or "agent").strip()
        record: dict[str, Any] = {
            "level": level,
            "role": role,
            "title": title,
            "status": status,
        }
        for opt_key in ("task", "note", "summary"):
            val = item.get(opt_key)
            if val is not None and str(val).strip():
                record[opt_key] = str(val).strip()
        prev = self._agents_state.get(agent_id)
        if prev != record:
            self._agents_state[agent_id] = record
            self._emit_event("agent", record)

    def _scan_agents(self) -> None:
        for stem, data in self._iter_changed_json(self._bus_dir_str):
            if data is None:
                continue
            for idx, entry in enumerate(_extract_bus_entries(data)):
                aid = str(
                    entry.get("conversation_id")
                    or entry.get("cid")
                    or entry.get("id")
                    or entry.get("slot")
                    or f"bus:{stem}:{idx}"
                ).strip()
                self._upsert_agent(aid, entry)

        for stem, data in self._iter_changed_json(self._shifts_dir_str, skip_suffix=".staleness.json"):
            if not isinstance(data, dict):
                continue
            status_val = str(data.get("status") or data.get("state") or "").strip().lower()
            aid = str(
                data.get("conversation_id")
                or data.get("cid")
                or data.get("id")
                or stem
            ).strip()
            if status_val in {"archived", "retired"}:
                self._agents_state.pop(aid, None)
                continue
            self._upsert_agent(aid, data)

        data, changed = self._read_json_cached(self._bus_directory_str)
        if changed and data is not None:
            for idx, entry in enumerate(_extract_bus_entries(data)):
                aid = str(
                    entry.get("conversation_id")
                    or entry.get("cid")
                    or entry.get("id")
                    or entry.get("slot")
                    or f"bus_dir:{idx}"
                ).strip()
                self._upsert_agent(aid, entry)

        for stem, data in self._iter_changed_json(self._lanes_dir_str):
            if not isinstance(data, dict):
                continue
            aid = str(
                data.get("conversation_id")
                or data.get("cid")
                or data.get("id")
                or data.get("slot")
                or stem
            ).strip()
            self._upsert_agent(aid, {"slot": stem, **data})

    def _scan_epics(self) -> None:
        data, changed = self._read_json_cached(self._mega_epics_str)
        if changed and data is not None:
            items: list[dict[str, Any]] = []
            if isinstance(data, list):
                items = [x for x in data if isinstance(x, dict)]
            elif isinstance(data, dict):
                raw_items = data.get("epics") or data.get("mega_epics") or data.get("items")
                if isinstance(raw_items, list):
                    items = [x for x in raw_items if isinstance(x, dict)]
                elif isinstance(raw_items, dict):
                    items = [{"id": k, **v} for k, v in raw_items.items() if isinstance(v, dict)]
            for idx, item in enumerate(items):
                eid = str(item.get("id") or item.get("number") or item.get("title") or f"epic-{idx}").strip()
                record = {
                    "title": str(item.get("title") or item.get("name") or eid).strip(),
                    "status": str(item.get("status") or item.get("state") or "active").strip(),
                }
                if self._epics_state.get(eid) != record:
                    self._epics_state[eid] = record
                    self._emit_event("epic", record)

        data, changed = self._read_json_cached(self._board_audit_str)
        if changed and isinstance(data, dict):
            stale = _safe_nonneg_int(data.get("stale_in_progress"))
            starved = _safe_nonneg_int(data.get("starved_mega_epics"))
            total = _safe_nonneg_int(data.get("total_findings"))
            status = "needs_attention" if (stale > 0 or starved > 0) else "healthy"
            record = {
                "title": "Backlog runway",
                "status": status,
                "stale_in_progress": stale,
                "starved_mega_epics": starved,
                "total_findings": total,
            }
            if self._epics_state.get("__board_audit__") != record:
                self._epics_state["__board_audit__"] = record
                self._emit_event("epic", record)

    def _scan_s0_speedups(self) -> None:
        for row in self._read_jsonl_incremental(self._cap_ledger_str):
            state_val = str(row.get("state") or "").strip().lower()
            if state_val == "invoked":
                continue
            kind_val = str(row.get("kind") or "").strip().lower()
            if kind_val in {"native_blood", "smartscript", "local", "zero_cost", ""}:
                self._s0_speedup_count += 1
                self._emit_event(
                    "s0_speedup",
                    {
                        "name": str(row.get("capability") or row.get("name") or row.get("tool") or "local check"),
                        "kind": kind_val or "local",
                        "duration_ms": row.get("duration_ms") or row.get("elapsed_ms"),
                    },
                )

        for row in self._read_jsonl_incremental(self._ss_receipts_str):
            self._s0_speedup_count += 1
            self._emit_event(
                "s0_speedup",
                {
                    "name": str(row.get("pack") or row.get("script") or row.get("name") or "smartscript"),
                    "kind": "smartscript",
                    "duration_ms": row.get("duration_ms") or row.get("elapsed_ms"),
                },
            )

    def _scan_ghost_hands(self) -> None:
        for ldir in self._lease_dir_strs:
            for stem, data in self._iter_changed_json(ldir):
                if not isinstance(data, dict):
                    continue
                entries = (
                    [item for item in data["leases"] if isinstance(item, dict)]
                    if isinstance(data.get("leases"), list)
                    else [data]
                )
                for entry in entries:
                    lease_id = str(
                        entry.get("lease_id")
                        or entry.get("id")
                        or (
                            stem
                            if any(
                                k in entry
                                for k in ("hdesk_name", "tab_group_id", "surface", "watch_url", "tier_b_paused")
                            )
                            else ""
                        )
                    ).strip()
                    if not lease_id:
                        continue
                    tier_b_paused = bool(
                        entry.get("tier_b_paused")
                        or entry.get("paused_for_tier_b")
                        or str(entry.get("status") or "").lower() in {"tier_b_paused", "paused"}
                    )
                    take_control_status = str(
                        entry.get("take_control_status")
                        or entry.get("control_state")
                        or ("human_control" if tier_b_paused else "autonomous")
                    )
                    record = {
                        "surface": str(entry.get("surface") or entry.get("backend") or "browser"),
                        "tier_b_paused": tier_b_paused,
                        "take_control_status": take_control_status,
                    }
                    if self._gh_seats_state.get(lease_id) != record:
                        self._gh_seats_state[lease_id] = record
                        self._emit_event("ghost_hands", record)

    def poll_delta(self, since_seq: int = 0) -> dict[str, Any]:
        """Incrementally poll all local ``.ops/`` telemetry sources and return delta events."""
        t0 = time.perf_counter()
        since = max(0, int(since_seq))
        with self._lock:
            self._scan_agents()
            self._scan_epics()
            self._scan_s0_speedups()
            self._scan_ghost_hands()

            n_agents = len(self._agents_state)
            n_epics = len(self._epics_state)
            n_s0 = self._s0_speedup_count
            n_gh = len(self._gh_seats_state)
            counts = {
                "agents": n_agents,
                "epics": n_epics,
                "s0_speedups": n_s0,
                "ghost_hands_seats": n_gh,
            }
            if since >= self._seq:
                events: list[dict[str, Any]] = []
            elif since == 0:
                events = list(self._events)
            else:
                events = self._events[since:]
            summary_key = (n_agents, n_epics, n_s0, n_gh)
            if self._cached_summary_key != summary_key:
                self._cached_summary_text = format_plain_english_event("summary", counts)
                self._cached_summary_key = summary_key
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "schema_version": LIVE_FEED_SCHEMA_VERSION,
                "generated_utc": _utc_now_iso(),
                "latest_seq": self._seq,
                "since_seq": since,
                "elapsed_ms": elapsed_ms,
                "counts": counts,
                "events": events,
                "summary": self._cached_summary_text,
            }


def collect_live_feed_delta(
    repo_root: Path | str | None = None,
    *,
    since_seq: int = 0,
    feed: LiveMissionFeed | None = None,
) -> dict[str, Any]:
    """Collect a real-time, zero-jargon Mission Control live-feed delta."""
    active_feed = feed if feed is not None else LiveMissionFeed(repo_root)
    return active_feed.poll_delta(since_seq=since_seq)
