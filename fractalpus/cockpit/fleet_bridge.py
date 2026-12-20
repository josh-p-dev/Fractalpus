"""Read-only fleet telemetry bridge for the Fractalpus Swarm Cockpit.

Tails shift cards, run manifests/completion markers, budget ledgers
(JSON / JSONL / SQLite read-only), and org vitals snapshots without ever
creating, modifying, or deleting any file in the monitored source paths.
Uses Python 3.10+ stdlib only.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any

from fractalpus.cockpit.anomaly import CockpitAnomalyMonitor
from fractalpus.cockpit.controls import ControlPlane
from fractalpus.cockpit.event_bus import ActorContext, EventBus
from fractalpus.cockpit.server import CockpitServer
from fractalpus.cockpit.state_index import StateIndex

logger = logging.getLogger(__name__)

TERMINAL_LANE_STATUSES: frozenset[str] = frozenset(
    {"completed", "done", "retired", "closed", "archived"}
)

_SQLITE_MAGIC = b"SQLite format 3\x00"


def _parse_cost_usd(value: Any) -> float | None:
    """Parse a measured USD cost strictly as float, or None if unmeasured.

    Rejects booleans, non-finite numbers (NaN/Inf), empty strings, and
    non-numeric values by returning ``None``. Never fabricates ``0.0``.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            fval = float(text)
        except ValueError:
            return None
        return fval if math.isfinite(fval) else None
    return None


def _extract_cost_usd(record: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    """Return the first valid measured USD cost among ``keys``, else ``None``."""
    for key in keys:
        if key in record:
            parsed = _parse_cost_usd(record.get(key))
            if parsed is not None:
                return parsed
    return None


def _normalize_status(raw: Any, *, default: str = "active") -> str:
    if raw is None:
        return default
    text = str(raw).strip()
    if not text:
        return default
    lowered = text.lower()
    if lowered in TERMINAL_LANE_STATUSES:
        return lowered
    return lowered


def _stable_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _bytes_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def _is_sqlite_file(path: Path) -> bool:
    if path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
        return True
    try:
        with open(path, "rb") as fh:
            header = fh.read(len(_SQLITE_MAGIC))
        return header == _SQLITE_MAGIC
    except OSError:
        return False


def _sqlite_ro_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


@dataclass
class FleetBridgeConfig:
    """Configuration for :class:`FleetTelemetryBridge`."""

    shifts_dir: Path | str
    runs_dir: Path | str | None = None
    budget_ledger_path: Path | str | None = None
    org_vitals_path: Path | str | None = None
    poll_interval_s: float = 1.0
    max_file_bytes: int = 2 * 1024 * 1024


@dataclass
class _PendingEvent:
    """Internal event staged before emission and cache commit."""

    event_type: str
    payload: dict[str, Any]
    cost_usd: float | None
    status: str
    actor: ActorContext
    lane_id: str
    correlation_id: str
    correlation_kind: str
    record_key: str
    record_fingerprint: str
    is_lane: bool = False
    is_terminal: bool = False


class FleetTelemetryBridge:
    """Read-only tailer translating fleet artifacts into Cockpit SwarmEvents."""

    def __init__(
        self,
        config: FleetBridgeConfig,
        event_bus: EventBus,
        state_index: StateIndex,
        anomaly_monitor: CockpitAnomalyMonitor | None = None,
    ) -> None:
        self.config = config
        self.event_bus = event_bus
        self.state_index = state_index
        self.anomaly_monitor = anomaly_monitor

        self._file_fingerprints: dict[str, tuple[int, int, str]] = {}
        self._record_fingerprints: dict[str, str] = {}
        self._known_lanes: set[str] = set()
        self._completed_lanes: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._running: bool = False

    def _read_file_if_changed(self, path: Path) -> tuple[bytes, tuple[int, int, str]] | None:
        """Read ``path`` strictly read-only if it exists, fits size limit, and changed.

        Returns ``(content_bytes, (mtime_ns, size, sha256))`` when changed, or
        ``None`` when absent, oversized, unreadable, or unchanged.
        """
        key = str(path.resolve())
        try:
            st = path.stat()
        except OSError:
            return None

        if not path.is_file():
            return None
        if st.st_size > self.config.max_file_bytes:
            logger.debug("Skipping oversized file %s (%d bytes)", path, st.st_size)
            return None

        prev = self._file_fingerprints.get(key)
        if prev is not None and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
            return None

        try:
            data = path.read_bytes()
        except OSError as exc:
            logger.debug("Failed to read %s: %s", path, exc)
            return None

        if len(data) > self.config.max_file_bytes:
            logger.debug("Skipping oversized read %s (%d bytes)", path, len(data))
            return None

        digest = _bytes_hash(data)
        fp = (st.st_mtime_ns, st.st_size, digest)
        if prev is not None and prev[2] == digest:
            # Same content despite mtime change; update cached fingerprint silently.
            self._file_fingerprints[key] = fp
            return None
        return data, fp

    def _read_json_if_changed(self, path: Path) -> tuple[Any, tuple[int, int, str]] | None:
        res = self._read_file_if_changed(path)
        if res is None:
            return None
        data, fp = res
        try:
            text = data.decode("utf-8")
            obj = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            logger.warning("Skipping malformed JSON file %s: %s", path, exc)
            return None
        return obj, fp

    def _stage_lane_record(
        self,
        *,
        lane_id: str,
        level: str,
        role: str,
        status: str,
        correlation_id: str,
        cost_usd: float | None,
        payload: dict[str, Any],
        source_tag: str,
    ) -> _PendingEvent | None:
        norm_status = _normalize_status(status, default="active")
        is_terminal = norm_status in TERMINAL_LANE_STATUSES
        record_key = f"lane:{lane_id}"
        fingerprint = _stable_hash(
            {
                "lane_id": lane_id,
                "level": level,
                "role": role,
                "status": norm_status,
                "correlation_id": correlation_id,
                "cost_usd": cost_usd,
                "payload": payload,
                "source": source_tag,
            }
        )
        if self._record_fingerprints.get(record_key) == fingerprint:
            return None

        if is_terminal and lane_id in self._completed_lanes:
            # Already emitted terminal completion for this exact lane state?
            # Fingerprint already differed, so emit lane_updated unless it is a
            # first-time completion transition.
            event_type = "lane_updated"
        elif is_terminal:
            event_type = "lane_completed"
        elif lane_id not in self._known_lanes:
            event_type = "lane_discovered"
        else:
            event_type = "lane_updated"

        actor = ActorContext(
            actor_id=lane_id,
            level=level or "L3",
            role=role or "worker",
            lane_id=lane_id,
            correlation_id=correlation_id,
            correlation_kind="direct",
        )
        return _PendingEvent(
            event_type=event_type,
            payload=payload,
            cost_usd=cost_usd,
            status=norm_status,
            actor=actor,
            lane_id=lane_id,
            correlation_id=correlation_id,
            correlation_kind="direct",
            record_key=record_key,
            record_fingerprint=fingerprint,
            is_lane=True,
            is_terminal=is_terminal,
        )

    def _scan_shift_card(
        self,
        path: Path,
        pending: list[_PendingEvent],
        pending_file_fps: dict[str, tuple[int, int, str]],
    ) -> None:
        res = self._read_json_if_changed(path)
        if res is None:
            return
        obj, fp = res
        pending_file_fps[str(path.resolve())] = fp
        if not isinstance(obj, dict):
            logger.debug("Skipping non-object shift card %s", path)
            return

        lane_id = _safe_str(obj.get("conversation_id") or obj.get("slot") or path.stem)
        if not lane_id:
            return

        level = _safe_str(obj.get("level"), "L3")
        role = _safe_str(obj.get("role"), "worker")
        status = _normalize_status(obj.get("status"), default="active")
        correlation_id = _safe_str(obj.get("parent_conversation_id"))
        cost_usd = _extract_cost_usd(obj, ("cost_usd", "actual_usd", "measured_cost_usd"))

        payload: dict[str, Any] = {
            "source": "shift_card",
            "file": path.name,
            "lane_id": lane_id,
            "conversation_id": _safe_str(obj.get("conversation_id")),
            "slot": _safe_str(obj.get("slot")),
            "level": level,
            "role": role,
            "status": status,
            "parent_conversation_id": correlation_id,
            "epic_issue": obj.get("epic_issue"),
            "ticket_issue": obj.get("ticket_issue"),
            "launch_utc": obj.get("launch_utc"),
            "updated_at": obj.get("updated_at"),
            "model": obj.get("model"),
            "workspace_root": obj.get("workspace_root"),
        }
        ev = self._stage_lane_record(
            lane_id=lane_id,
            level=level,
            role=role,
            status=status,
            correlation_id=correlation_id,
            cost_usd=cost_usd,
            payload=payload,
            source_tag="shift_card",
        )
        if ev is not None:
            pending.append(ev)

    def _scan_shifts_dir(
        self,
        pending: list[_PendingEvent],
        pending_file_fps: dict[str, tuple[int, int, str]],
    ) -> None:
        shifts_dir = Path(self.config.shifts_dir)
        if not shifts_dir.is_dir():
            return
        try:
            entries = sorted(shifts_dir.glob("*.json"))
        except OSError as exc:
            logger.debug("Failed to list shifts_dir %s: %s", shifts_dir, exc)
            return
        for entry in entries:
            self._scan_shift_card(entry, pending, pending_file_fps)

    def _scan_manifest(
        self,
        path: Path,
        pending: list[_PendingEvent],
        pending_file_fps: dict[str, tuple[int, int, str]],
    ) -> None:
        res = self._read_json_if_changed(path)
        if res is None:
            return
        obj, fp = res
        pending_file_fps[str(path.resolve())] = fp
        if not isinstance(obj, dict):
            return
        conversations = obj.get("conversations")
        if not isinstance(conversations, list):
            return

        for idx, item in enumerate(conversations):
            if not isinstance(item, dict):
                continue
            lane_id = _safe_str(
                item.get("conversation_id") or item.get("slot") or f"{path.stem}:{idx}"
            )
            if not lane_id:
                continue
            level = _safe_str(item.get("level"), "L3")
            role = _safe_str(item.get("role"), "worker")
            status = _normalize_status(item.get("status"), default="active")
            correlation_id = _safe_str(
                item.get("parent_conversation_id") or obj.get("parent_conversation_id")
            )
            cost_usd = _extract_cost_usd(item, ("cost_usd", "actual_usd", "measured_cost_usd"))
            payload: dict[str, Any] = {
                "source": "manifest",
                "file": path.name,
                "lane_id": lane_id,
                "conversation_id": _safe_str(item.get("conversation_id")),
                "slot": _safe_str(item.get("slot")),
                "level": level,
                "role": role,
                "status": status,
                "parent_conversation_id": correlation_id,
                "model": item.get("model"),
                "workspace_root": item.get("workspace_root"),
            }
            ev = self._stage_lane_record(
                lane_id=lane_id,
                level=level,
                role=role,
                status=status,
                correlation_id=correlation_id,
                cost_usd=cost_usd,
                payload=payload,
                source_tag="manifest",
            )
            if ev is not None:
                pending.append(ev)

    def _scan_done_marker(
        self,
        path: Path,
        pending: list[_PendingEvent],
        pending_file_fps: dict[str, tuple[int, int, str]],
    ) -> None:
        res = self._read_json_if_changed(path)
        if res is None:
            return
        obj, fp = res
        pending_file_fps[str(path.resolve())] = fp
        if not isinstance(obj, dict):
            return

        lane_id = _safe_str(
            obj.get("conversation_id") or obj.get("slot") or path.parent.name
        )
        if not lane_id:
            return

        raw_status = obj.get("status")
        norm_status = _normalize_status(raw_status, default="completed")
        if norm_status not in TERMINAL_LANE_STATUSES:
            norm_status = "completed"

        level = _safe_str(obj.get("level"), "L3")
        role = _safe_str(obj.get("role"), "worker")
        correlation_id = _safe_str(obj.get("parent_conversation_id"))
        cost_usd = _extract_cost_usd(obj, ("cost_usd", "actual_usd", "measured_cost_usd"))

        payload: dict[str, Any] = {
            "source": "done_marker",
            "file": path.name,
            "lane_id": lane_id,
            "conversation_id": _safe_str(obj.get("conversation_id")),
            "slot": _safe_str(obj.get("slot")),
            "status": norm_status,
            "reported_status": raw_status,
            "exit_code": obj.get("exit_code"),
            "cost_usd": cost_usd,
        }
        ev = self._stage_lane_record(
            lane_id=lane_id,
            level=level,
            role=role,
            status=norm_status,
            correlation_id=correlation_id,
            cost_usd=cost_usd,
            payload=payload,
            source_tag="done_marker",
        )
        if ev is not None:
            pending.append(ev)

    def _scan_runs_dir(
        self,
        pending: list[_PendingEvent],
        pending_file_fps: dict[str, tuple[int, int, str]],
    ) -> None:
        if self.config.runs_dir is None:
            return
        runs_dir = Path(self.config.runs_dir)
        if not runs_dir.is_dir():
            return
        try:
            for root, dirs, files in os.walk(runs_dir, followlinks=False):
                dirs.sort()
                root_path = Path(root)
                for fname in sorted(files):
                    lower = fname.lower()
                    fpath = root_path / fname
                    if lower.startswith("manifest") and lower.endswith(".json"):
                        self._scan_manifest(fpath, pending, pending_file_fps)
                    elif fname == "DONE.json":
                        self._scan_done_marker(fpath, pending, pending_file_fps)
        except OSError as exc:
            logger.debug("Failed walking runs_dir %s: %s", runs_dir, exc)

    def _read_budget_sqlite(self, path: Path) -> tuple[dict[str, Any], float | None] | None:
        uri = _sqlite_ro_uri(path)
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }

            reservations: list[dict[str, Any]] = []
            measured_values: list[float] = []
            unmeasured_count = 0
            if "reservations" in tables:
                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(reservations)").fetchall()
                }
                wanted = [
                    c
                    for c in (
                        "actual_usd",
                        "estimated_usd",
                        "state",
                        "agent_id",
                        "scope_key",
                        "window_id",
                    )
                    if c in cols
                ]
                if wanted:
                    query = f"SELECT {', '.join(wanted)} FROM reservations"
                    for row in conn.execute(query).fetchall():
                        rec = {c: row[c] for c in wanted}
                        actual = _parse_cost_usd(rec.get("actual_usd"))
                        if actual is not None:
                            measured_values.append(actual)
                        else:
                            unmeasured_count += 1
                        rec["actual_usd"] = actual
                        if "estimated_usd" in rec:
                            rec["estimated_usd"] = _parse_cost_usd(rec.get("estimated_usd"))
                        reservations.append(rec)

            window_spend: list[dict[str, Any]] = []
            window_spent_values: list[float] = []
            if "window_spend" in tables:
                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(window_spend)").fetchall()
                }
                wanted = [c for c in ("window_id", "scope_key", "spent_usd") if c in cols]
                if wanted:
                    query = f"SELECT {', '.join(wanted)} FROM window_spend"
                    for row in conn.execute(query).fetchall():
                        rec = {c: row[c] for c in wanted}
                        spent = _parse_cost_usd(rec.get("spent_usd"))
                        if spent is not None:
                            window_spent_values.append(spent)
                        rec["spent_usd"] = spent
                        window_spend.append(rec)

            # Only report a numeric cost_usd when at least one measured value exists.
            total_cost_usd: float | None
            if window_spent_values:
                total_cost_usd = sum(window_spent_values)
            elif measured_values:
                total_cost_usd = sum(measured_values)
            else:
                total_cost_usd = None

            payload: dict[str, Any] = {
                "source": "budget_ledger_sqlite",
                "file": path.name,
                "reservation_count": len(reservations),
                "unmeasured_reservations": unmeasured_count,
                "measured_cost_usd": total_cost_usd,
                "window_spend": window_spend,
                "reservations": reservations,
            }
            return payload, total_cost_usd
        except (sqlite3.Error, OSError, ValueError) as exc:
            logger.warning("Failed to read SQLite budget ledger %s: %s", path, exc)
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def _summarize_budget_records(
        self, records: list[dict[str, Any]], source: str, file_name: str
    ) -> tuple[dict[str, Any], float | None]:
        measured: list[float] = []
        unmeasured = 0
        for rec in records:
            cost = _extract_cost_usd(
                rec, ("actual_usd", "cost_usd", "spent_usd", "measured_cost_usd")
            )
            if cost is not None:
                measured.append(cost)
            else:
                unmeasured += 1
        total_cost: float | None = sum(measured) if measured else None
        payload: dict[str, Any] = {
            "source": source,
            "file": file_name,
            "record_count": len(records),
            "unmeasured_records": unmeasured,
            "measured_cost_usd": total_cost,
        }
        return payload, total_cost

    def _scan_budget_ledger(
        self,
        pending: list[_PendingEvent],
        pending_file_fps: dict[str, tuple[int, int, str]],
    ) -> None:
        if self.config.budget_ledger_path is None:
            return
        path = Path(self.config.budget_ledger_path)
        if not path.is_file():
            return

        key = str(path.resolve())
        if _is_sqlite_file(path):
            try:
                st = path.stat()
            except OSError:
                return
            if st.st_size > self.config.max_file_bytes:
                logger.debug("Skipping oversized SQLite ledger %s (%d bytes)", path, st.st_size)
                return
            res = self._read_budget_sqlite(path)
            if res is None:
                return
            payload, cost_usd = res
            digest = _stable_hash(payload)
            prev = self._file_fingerprints.get(key)
            if prev is not None and prev[2] == digest:
                return
            pending_file_fps[key] = (st.st_mtime_ns, st.st_size, digest)
        else:
            file_res = self._read_file_if_changed(path)
            if file_res is None:
                return
            data, fp = file_res
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                logger.warning("Skipping unreadable budget ledger %s: %s", path, exc)
                return

            if path.suffix.lower() == ".jsonl":
                records: list[dict[str, Any]] = []
                for line in text.splitlines():
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        item = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict):
                        records.append(item)
                payload, cost_usd = self._summarize_budget_records(
                    records, "budget_ledger_jsonl", path.name
                )
            else:
                try:
                    obj = json.loads(text)
                except json.JSONDecodeError as exc:
                    logger.warning("Skipping malformed JSON budget ledger %s: %s", path, exc)
                    return
                if isinstance(obj, list):
                    records = [r for r in obj if isinstance(r, dict)]
                    payload, cost_usd = self._summarize_budget_records(
                        records, "budget_ledger_json_list", path.name
                    )
                elif isinstance(obj, dict):
                    cost_usd = _extract_cost_usd(
                        obj, ("actual_usd", "cost_usd", "spent_usd", "measured_cost_usd")
                    )
                    payload = {
                        "source": "budget_ledger_json",
                        "file": path.name,
                        "measured_cost_usd": cost_usd,
                        "snapshot": obj,
                    }
                else:
                    return
            pending_file_fps[key] = fp

        record_key = f"budget:{key}"
        record_fp = _stable_hash({"payload": payload, "cost_usd": cost_usd})
        if self._record_fingerprints.get(record_key) == record_fp:
            return

        pending.append(
            _PendingEvent(
                event_type="budget_snapshot",
                payload=payload,
                cost_usd=cost_usd,
                status="ok",
                actor=ActorContext(
                    actor_id="fleet_bridge",
                    level="L0",
                    role="telemetry",
                    lane_id="budget_ledger",
                    correlation_kind="direct",
                ),
                lane_id="budget_ledger",
                correlation_id="",
                correlation_kind="direct",
                record_key=record_key,
                record_fingerprint=record_fp,
            )
        )

    def _scan_org_vitals(
        self,
        pending: list[_PendingEvent],
        pending_file_fps: dict[str, tuple[int, int, str]],
    ) -> None:
        if self.config.org_vitals_path is None:
            return
        path = Path(self.config.org_vitals_path)
        if not path.is_file():
            return
        res = self._read_json_if_changed(path)
        if res is None:
            return
        obj, fp = res
        key = str(path.resolve())
        pending_file_fps[key] = fp
        if not isinstance(obj, dict):
            return

        cost_usd = _extract_cost_usd(obj, ("cost_usd", "measured_cost_usd", "actual_usd"))
        payload: dict[str, Any] = {
            "source": "org_vitals",
            "file": path.name,
            "snapshot": obj,
        }
        record_key = f"vitals:{key}"
        record_fp = _stable_hash({"payload": payload, "cost_usd": cost_usd})
        if self._record_fingerprints.get(record_key) == record_fp:
            return

        pending.append(
            _PendingEvent(
                event_type="vitals_snapshot",
                payload=payload,
                cost_usd=cost_usd,
                status="ok",
                actor=ActorContext(
                    actor_id="fleet_bridge",
                    level="L0",
                    role="telemetry",
                    lane_id="org_vitals",
                    correlation_kind="direct",
                ),
                lane_id="org_vitals",
                correlation_id="",
                correlation_kind="direct",
                record_key=record_key,
                record_fingerprint=record_fp,
            )
        )

    def _scan_all(self) -> tuple[list[_PendingEvent], dict[str, tuple[int, int, str]]]:
        pending: list[_PendingEvent] = []
        pending_file_fps: dict[str, tuple[int, int, str]] = {}
        self._scan_shifts_dir(pending, pending_file_fps)
        self._scan_runs_dir(pending, pending_file_fps)
        self._scan_budget_ledger(pending, pending_file_fps)
        self._scan_org_vitals(pending, pending_file_fps)
        return pending, pending_file_fps

    def _commit_record(self, item: _PendingEvent) -> None:
        self._record_fingerprints[item.record_key] = item.record_fingerprint
        if item.is_lane:
            self._known_lanes.add(item.lane_id)
            if item.is_terminal:
                self._completed_lanes.add(item.lane_id)

    async def _emit_pending(
        self,
        pending: list[_PendingEvent],
        pending_file_fps: dict[str, tuple[int, int, str]],
    ) -> int:
        emitted = 0
        for item in pending:
            ev = await self.event_bus.emit(
                item.event_type,
                item.payload,
                cost_usd=item.cost_usd,
                status=item.status,
                actor=item.actor,
                lane_id=item.lane_id,
                correlation_id=item.correlation_id,
                correlation_kind=item.correlation_kind,
            )
            self.state_index.ingest_event(ev)
            if self.anomaly_monitor is not None:
                self.anomaly_monitor.record_event(ev)
            self._commit_record(item)
            emitted += 1
        self._file_fingerprints.update(pending_file_fps)
        return emitted

    async def poll_once_async(self) -> int:
        """Scan all configured sources once and emit newly discovered/changed events."""
        pending, pending_file_fps = self._scan_all()
        if not pending:
            self._file_fingerprints.update(pending_file_fps)
            return 0
        return await self._emit_pending(pending, pending_file_fps)

    def poll_once(self) -> int:
        """Synchronous convenience wrapper for single-shot polling.

        Handles repeated calls on an unstarted :class:`EventBus` cleanly by
        starting, draining/stopping, and resetting its stopped flag & loop-bound
        asyncio primitives after each call so no event loop state or file
        descriptors leak across calls.
        """
        pending, pending_file_fps = self._scan_all()
        if not pending:
            self._file_fingerprints.update(pending_file_fps)
            return 0

        if self.event_bus._stopped and not self.event_bus._running:
            raise RuntimeError("EventBus has been stopped")

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError(
                "poll_once() cannot be called from a running event loop; "
                "use 'await poll_once_async()' instead"
            )

        was_running = self.event_bus._running

        async def _run_sync() -> int:
            if not was_running:
                await self.event_bus.start()
            try:
                return await self._emit_pending(pending, pending_file_fps)
            finally:
                if not was_running:
                    await self.event_bus.stop()
                    # Allow repeated sync poll_once() calls or a later start()
                    # on the same EventBus without leaking closed-loop primitives.
                    self.event_bus._stopped = False
                    self.event_bus._writer_queue = asyncio.Queue()
                    self.event_bus._callback_queue = asyncio.Queue()
                    self.event_bus._flush_event = asyncio.Event()
                    self.event_bus._rotate_lock = asyncio.Lock()

        return asyncio.run(_run_sync())

    async def _poll_loop(self) -> None:
        interval = max(0.05, float(self.config.poll_interval_s))
        while self._running:
            try:
                await self.poll_once_async()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("FleetTelemetryBridge poll error: %s", exc)
            await asyncio.sleep(interval)

    async def start(self) -> None:
        """Perform an initial poll and start the background polling task."""
        if self._running:
            return
        self._running = True
        await self.poll_once_async()
        self._task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        """Cancel and await the background polling task."""
        self._running = False
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


@dataclass
class CockpitStack:
    """Bundled runtime stack for the live Fractalpus Swarm Cockpit."""

    event_bus: EventBus
    state_index: StateIndex
    controls: ControlPlane
    anomaly_monitor: CockpitAnomalyMonitor
    server: CockpitServer
    bridge: FleetTelemetryBridge
    _temp_dir: tempfile.TemporaryDirectory[str] | None = field(default=None, repr=False)

    @property
    def host(self) -> str:
        return self.server.host

    @property
    def port(self) -> int:
        return self.server.port

    @property
    def url(self) -> str:
        host = self.host
        if host == "::1" or (":" in host and not host.startswith("[")):
            return f"http://[{host}]:{self.port}"
        return f"http://{host}:{self.port}"

    async def start(self) -> tuple[str, int]:
        """Start event bus, telemetry bridge, and HTTP/SSE server."""
        await self.event_bus.start()
        await self.bridge.start()
        return await self.server.start()

    async def stop(self) -> None:
        """Stop bridge, server, and event bus, close state index, and clean temp dir."""
        try:
            await self.bridge.stop()
        finally:
            try:
                await self.server.stop()
            finally:
                try:
                    await self.event_bus.stop()
                finally:
                    try:
                        self.state_index.close()
                    finally:
                        if self._temp_dir is not None:
                            temp_dir = self._temp_dir
                            self._temp_dir = None
                            temp_dir.cleanup()


def build_cockpit_stack(
    shifts_dir: Path | str,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    runs_dir: Path | str | None = None,
    budget_ledger_path: Path | str | None = None,
    org_vitals_path: Path | str | None = None,
    poll_interval_s: float = 1.0,
    db_path: Path | str | None = None,
    events_path: Path | str | None = None,
    control_state_dir: Path | str | None = None,
    sse_keepalive_s: float = 15.0,
) -> CockpitStack:
    """Assemble a complete :class:`CockpitStack` wired to read-only fleet sources."""
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if db_path is None or events_path is None or control_state_dir is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="fractalpus_cockpit_")
        base = Path(temp_dir.name)
        resolved_db = Path(db_path) if db_path is not None else base / "state.sqlite3"
        resolved_events = Path(events_path) if events_path is not None else base / "events.jsonl"
        resolved_ctrl = (
            Path(control_state_dir) if control_state_dir is not None else base / "controls"
        )
    else:
        resolved_db = Path(db_path)
        resolved_events = Path(events_path)
        resolved_ctrl = Path(control_state_dir)

    event_bus = EventBus(resolved_events)
    state_index = StateIndex(resolved_db)
    controls = ControlPlane(resolved_ctrl, event_bus=event_bus, state_index=state_index)
    anomaly_monitor = CockpitAnomalyMonitor()
    config = FleetBridgeConfig(
        shifts_dir=shifts_dir,
        runs_dir=runs_dir,
        budget_ledger_path=budget_ledger_path,
        org_vitals_path=org_vitals_path,
        poll_interval_s=poll_interval_s,
    )
    bridge = FleetTelemetryBridge(
        config=config,
        event_bus=event_bus,
        state_index=state_index,
        anomaly_monitor=anomaly_monitor,
    )
    server = CockpitServer(
        event_bus,
        state_index,
        controls,
        anomaly_monitor=anomaly_monitor,
        host=host,
        port=port,
        sse_keepalive_s=sse_keepalive_s,
    )
    return CockpitStack(
        event_bus=event_bus,
        state_index=state_index,
        controls=controls,
        anomaly_monitor=anomaly_monitor,
        server=server,
        bridge=bridge,
        _temp_dir=temp_dir,
    )
