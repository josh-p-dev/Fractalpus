"""Ghost Hands Watchable Mosaic Swarm Orchestrator.

Provides:
- ``SurfaceKind`` and ``SurfaceStatus`` enums for isolated Ghost Hands surfaces.
- ``SwarmSurface`` dataclass representing a virtual desktop or browser tab group.
- ``GhostHandsSwarmOrchestrator`` for concurrent, AIMD-paced surface dispatch with
  strict per-surface Tier-B wall pausing (siblings never stall).
- ``WatchableMosaicServer``: loopback-only, bearer/query-token-authenticated
  dark-mode HTML5 dashboard with live AIMD telemetry and per-tile Pause /
  Take Control / Resume controls.
"""

from __future__ import annotations

import hmac
import json
import secrets
import threading
import time
import types
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Self
from urllib.parse import parse_qs, unquote, urlparse

from fractalpus.ghost_hands.aimd_governor import AimdConcurrencyGovernor


class SurfaceKind(str, Enum):
    """Kind of isolated Ghost Hands execution surface."""

    HDESK = "hdesk"
    BROWSER_TAB_GROUP = "browser_tab_group"


class SurfaceStatus(str, Enum):
    """Lifecycle status of a single Ghost Hands swarm surface."""

    QUEUED = "queued"
    RUNNING = "running"
    PAUSED_TIER_B = "paused_tier_b"
    PAUSED_USER = "paused_user"
    HUMAN_CONTROL = "human_control"
    COMPLETED = "completed"
    FAILED = "failed"


_PAUSED_STATUSES = frozenset(
    {
        SurfaceStatus.PAUSED_TIER_B,
        SurfaceStatus.PAUSED_USER,
        SurfaceStatus.HUMAN_CONTROL,
    }
)


class HumanControlActiveError(RuntimeError):
    """Raised when a worker attempts to act while a surface is paused or human-controlled."""


def _new_set_event() -> threading.Event:
    event = threading.Event()
    event.set()
    return event


@dataclass
class SwarmSurface:
    """State and telemetry record for a single Ghost Hands swarm surface."""

    surface_id: str
    kind: SurfaceKind
    title: str
    status: SurfaceStatus = SurfaceStatus.QUEUED
    tier_b_wall_reason: str | None = None
    preview_text: str = ""
    logs: list[str] = field(default_factory=list)
    result: Any = None
    error: str | None = None
    started_at: float | None = None
    updated_at: float = field(default_factory=time.time)
    ownership_epoch: int = 0
    handoff_epoch: int = 0
    handoff_status: str = "none"
    worker_acknowledged_suspension: bool = False
    control_transfer_completed: bool = False
    worker_ack_by: str = ""
    worker_ack_at: float | None = None
    _worker_active: bool = field(default=False, repr=False)
    _resume_event: threading.Event = field(default_factory=_new_set_event, repr=False)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary omitting internal sync primitives."""
        return {
            "surface_id": self.surface_id,
            "kind": self.kind.value if isinstance(self.kind, SurfaceKind) else str(self.kind),
            "title": self.title,
            "status": (
                self.status.value if isinstance(self.status, SurfaceStatus) else str(self.status)
            ),
            "tier_b_wall_reason": self.tier_b_wall_reason,
            "preview_text": self.preview_text,
            "logs": list(self.logs),
            "result": self.result,
            "error": self.error,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "ownership_epoch": self.ownership_epoch,
            "handoff_epoch": self.handoff_epoch,
            "handoff_status": self.handoff_status,
            "worker_acknowledged_suspension": self.worker_acknowledged_suspension,
            "control_transfer_completed": self.control_transfer_completed,
            "worker_ack_by": self.worker_ack_by,
            "worker_ack_at": self.worker_ack_at,
            "worker_active": self._worker_active,
        }


class _ActiveSlotTracker:
    """Condition-based concurrency gate that allows temporary slot release while paused.

    There is no static upper cap; the allowed concurrency comes dynamically from
    the AIMD governor on each evaluation.
    """

    def __init__(self, governor: AimdConcurrencyGovernor) -> None:
        self._governor = governor
        self._cond = threading.Condition()
        self._active = 0

    def _current_limit(self) -> int:
        decision = self._governor.evaluate()
        if isinstance(decision, int):
            return max(1, decision)
        if hasattr(decision, "current_concurrency"):
            return max(1, int(decision.current_concurrency))
        if hasattr(decision, "concurrency"):
            return max(1, int(decision.concurrency))
        if isinstance(decision, dict):
            for key in ("current_concurrency", "concurrency", "limit"):
                if key in decision:
                    return max(1, int(decision[key]))
        if hasattr(self._governor, "current_concurrency"):
            return max(1, int(self._governor.current_concurrency))
        return 1

    def acquire(self) -> None:
        with self._cond:
            while self._active >= self._current_limit():
                self._cond.wait(timeout=0.05)
            self._active += 1

    def release(self) -> None:
        with self._cond:
            if self._active > 0:
                self._active -= 1
            self._cond.notify_all()


class GhostHandsSwarmOrchestrator:
    """Coordinates parallel Ghost Hands surfaces paced by an AIMD governor."""

    def __init__(
        self,
        governor: AimdConcurrencyGovernor | None = None,
        *,
        default_log_limit: int = 100,
    ) -> None:
        self.governor = governor if governor is not None else AimdConcurrencyGovernor()
        self.default_log_limit = max(1, int(default_log_limit))
        self._lock = threading.RLock()
        self._surfaces: dict[str, SwarmSurface] = {}
        self._active_slots: dict[str, _ActiveSlotTracker] = {}
        self._thread_local = threading.local()

    def register_surface(
        self,
        surface_id: str,
        kind: SurfaceKind | str,
        title: str = "",
        *,
        preview_text: str = "",
    ) -> SwarmSurface:
        """Register a new surface (or return an updated entry if already registered)."""
        resolved_kind = kind if isinstance(kind, SurfaceKind) else SurfaceKind(kind)
        with self._lock:
            existing = self._surfaces.get(surface_id)
            if existing is not None:
                return existing
            surface = SwarmSurface(
                surface_id=surface_id,
                kind=resolved_kind,
                title=title or surface_id,
                preview_text=preview_text,
            )
            self._surfaces[surface_id] = surface
            return surface

    def get_surface(self, surface_id: str) -> SwarmSurface | None:
        """Return the surface for ``surface_id``, or ``None`` if missing."""
        with self._lock:
            return self._surfaces.get(surface_id)

    def _require_surface(self, surface_id: str) -> SwarmSurface:
        surface = self.get_surface(surface_id)
        if surface is None:
            raise KeyError(f"Unknown surface: {surface_id}")
        return surface

    def list_surfaces(self) -> list[SwarmSurface]:
        """Return all registered surfaces in registration order."""
        with self._lock:
            return list(self._surfaces.values())

    def update_surface_preview(
        self,
        surface_id: str,
        preview_text: str,
        log_line: str | None = None,
    ) -> SwarmSurface:
        """Update a surface's live preview text and optionally append a log line."""
        with self._lock:
            surface = self._require_surface(surface_id)
            surface.preview_text = preview_text
            if log_line is not None:
                surface.logs.append(str(log_line))
                if len(surface.logs) > self.default_log_limit:
                    surface.logs = surface.logs[-self.default_log_limit :]
            surface.updated_at = time.time()
            return surface

    def _release_slot_if_held(self, surface_id: str) -> _ActiveSlotTracker | None:
        tracker = self._active_slots.get(surface_id)
        held = getattr(self._thread_local, "held_surface_id", None)
        if tracker is not None and held == surface_id:
            tracker.release()
            self._thread_local.held_surface_id = None
            return tracker
        return None

    def _reacquire_slot_if_released(
        self,
        surface_id: str,
        tracker: _ActiveSlotTracker | None,
    ) -> None:
        if tracker is not None:
            tracker.acquire()
            self._thread_local.held_surface_id = surface_id

    def _append_log_locked(self, surface: SwarmSurface, line: str) -> None:
        surface.logs.append(line)
        if len(surface.logs) > self.default_log_limit:
            surface.logs = surface.logs[-self.default_log_limit :]

    def _record_ack_locked(self, surface: SwarmSurface, worker_id: str) -> None:
        surface.worker_acknowledged_suspension = True
        surface.handoff_status = "acknowledged"
        surface.worker_ack_by = worker_id
        surface.worker_ack_at = time.time()
        if surface.status == SurfaceStatus.HUMAN_CONTROL:
            surface.control_transfer_completed = True

    def trigger_tier_b_wall(
        self,
        surface_id: str,
        reason: str,
        wait: bool = True,
        timeout: float | None = None,
    ) -> bool:
        """Pause only ``surface_id`` at a Tier-B wall without stalling siblings."""
        with self._lock:
            surface = self._require_surface(surface_id)
            surface.status = SurfaceStatus.PAUSED_TIER_B
            surface.tier_b_wall_reason = reason
            surface.ownership_epoch += 1
            surface.handoff_epoch += 1
            surface.control_transfer_completed = False
            if wait:
                self._record_ack_locked(surface, "cooperative_wait")
            else:
                surface.worker_acknowledged_suspension = False
                surface.handoff_status = "pending_worker_ack"
                surface.worker_ack_by = ""
                surface.worker_ack_at = None
            self._append_log_locked(surface, f"[tier-b wall] {reason}")
            surface.updated_at = time.time()
            surface._resume_event.clear()
            resume_event = surface._resume_event

        if not wait:
            return False

        released_tracker = self._release_slot_if_held(surface_id)
        try:
            return resume_event.wait(timeout=timeout)
        finally:
            self._reacquire_slot_if_released(surface_id, released_tracker)

    def pause_surface(self, surface_id: str, reason: str | None = None) -> SwarmSurface:
        """Pause a single surface on user request."""
        with self._lock:
            surface = self._require_surface(surface_id)
            surface.status = SurfaceStatus.PAUSED_USER
            surface.ownership_epoch += 1
            surface.handoff_epoch += 1
            surface.control_transfer_completed = False
            if surface._worker_active:
                surface.worker_acknowledged_suspension = False
                surface.handoff_status = "pending_worker_ack"
                surface.worker_ack_by = ""
                surface.worker_ack_at = None
            else:
                self._record_ack_locked(surface, "no_active_worker")
            if reason is not None:
                surface.tier_b_wall_reason = reason
                self._append_log_locked(surface, f"[paused] {reason}")
            surface.updated_at = time.time()
            surface._resume_event.clear()
            return surface

    def take_control(self, surface_id: str) -> SwarmSurface:
        """Transfer control of a single surface to the human operator (fail-closed)."""
        with self._lock:
            surface = self._require_surface(surface_id)
            surface.status = SurfaceStatus.HUMAN_CONTROL
            surface.ownership_epoch += 1
            surface.handoff_epoch += 1
            surface._resume_event.clear()
            if surface._worker_active:
                surface.worker_acknowledged_suspension = False
                surface.handoff_status = "pending_worker_ack"
                surface.control_transfer_completed = False
                surface.worker_ack_by = ""
                surface.worker_ack_at = None
                self._append_log_locked(
                    surface,
                    "[human control] Takeover locked; awaiting worker suspension ack",
                )
            else:
                self._record_ack_locked(surface, "no_active_worker")
                self._append_log_locked(
                    surface,
                    "[human control] Operator took control of surface",
                )
            surface.updated_at = time.time()
            return surface

    def acknowledge_suspension(
        self,
        surface_id: str,
        *,
        worker_id: str = "worker",
        epoch: int | None = None,
    ) -> SwarmSurface:
        """Acknowledge cooperative worker suspension at an action boundary."""
        with self._lock:
            surface = self._require_surface(surface_id)
            if epoch is not None and int(epoch) != surface.handoff_epoch:
                raise ValueError(
                    f"Stale suspension ack for surface {surface_id!r}: "
                    f"epoch {epoch} != current handoff_epoch {surface.handoff_epoch}"
                )
            if surface.status not in _PAUSED_STATUSES and surface._resume_event.is_set():
                raise ValueError(
                    f"Surface {surface_id!r} is not paused or human-controlled "
                    f"(status={surface.status.value})"
                )
            ack_by = str(worker_id).strip() or "worker"
            self._record_ack_locked(surface, ack_by)
            self._append_log_locked(surface, f"[worker ack] Suspension acknowledged by {ack_by}")
            surface.updated_at = time.time()
            return surface

    def begin_action(
        self,
        surface_id: str,
        *,
        expected_epoch: int | None = None,
        action_name: str = "",
    ) -> int:
        """Fail-closed ownership gate checked immediately before dispatching any action."""
        with self._lock:
            surface = self._require_surface(surface_id)
            if surface.status in _PAUSED_STATUSES or not surface._resume_event.is_set():
                if surface.status in _PAUSED_STATUSES:
                    self._record_ack_locked(surface, "action_boundary_gate")
                label = action_name or "action"
                self._append_log_locked(
                    surface,
                    f"[ownership] Refused dispatch of {label} while {surface.status.value}",
                )
                surface.updated_at = time.time()
                raise HumanControlActiveError(
                    f"Refusing to dispatch {label} on {surface_id!r}: status={surface.status.value}"
                )
            if expected_epoch is not None and int(expected_epoch) != surface.ownership_epoch:
                raise HumanControlActiveError(
                    f"Refusing to dispatch {action_name or 'action'} on {surface_id!r}: "
                    f"ownership epoch changed ({expected_epoch} != {surface.ownership_epoch})"
                )
            return surface.ownership_epoch

    def resume_surface(self, surface_id: str) -> SwarmSurface:
        """Resume a paused or human-controlled surface."""
        with self._lock:
            surface = self._require_surface(surface_id)
            if surface.status in _PAUSED_STATUSES:
                surface.status = SurfaceStatus.RUNNING
                surface.tier_b_wall_reason = None
                surface.ownership_epoch += 1
                surface.handoff_status = "resumed"
                surface.worker_acknowledged_suspension = False
                surface.control_transfer_completed = False
                surface.worker_ack_by = ""
                surface.worker_ack_at = None
                self._append_log_locked(surface, "[resumed] Surface resumed")
            surface.updated_at = time.time()
            surface._resume_event.set()
            return surface

    def wait_if_paused(self, surface_id: str, timeout: float | None = None) -> bool:
        """Block the calling thread while ``surface_id`` is paused, releasing its slot."""
        with self._lock:
            surface = self._require_surface(surface_id)
            resume_event = surface._resume_event
            paused = surface.status in _PAUSED_STATUSES or not resume_event.is_set()
            if paused and surface.status in _PAUSED_STATUSES:
                self._record_ack_locked(surface, "action_boundary_wait")
                surface.updated_at = time.time()
        if not paused:
            return True
        released_tracker = self._release_slot_if_held(surface_id)
        try:
            return resume_event.wait(timeout=timeout)
        finally:
            self._reacquire_slot_if_released(surface_id, released_tracker)

    def _default_worker(self, surface: SwarmSurface) -> Any:
        self.update_surface_preview(
            surface.surface_id,
            surface.preview_text or f"Surface {surface.surface_id} completed.",
            log_line=f"[done] {surface.surface_id}",
        )
        return {"surface_id": surface.surface_id, "status": SurfaceStatus.COMPLETED.value}

    def run_swarm(
        self,
        surfaces: list[SwarmSurface | str],
        worker_fn: Callable[[SwarmSurface], Any] | None = None,
    ) -> dict[str, SwarmSurface]:
        """Dispatch surfaces concurrently using threads paced by ``self.governor``.

        Paused or Tier-B-walled surfaces release their active concurrency slot so
        sibling surfaces continue executing even when current concurrency is 1.
        """
        fn = worker_fn if worker_fn is not None else self._default_worker
        resolved: list[SwarmSurface] = []
        for item in surfaces:
            if isinstance(item, SwarmSurface):
                with self._lock:
                    existing = self._surfaces.get(item.surface_id)
                    if existing is None:
                        self._surfaces[item.surface_id] = item
                        resolved.append(item)
                    else:
                        resolved.append(existing)
            else:
                resolved.append(self._require_surface(item))

        tracker = _ActiveSlotTracker(self.governor)
        threads: list[threading.Thread] = []

        def _execute(surface: SwarmSurface) -> None:
            with self._lock:
                self._active_slots[surface.surface_id] = tracker
            tracker.acquire()
            self._thread_local.held_surface_id = surface.surface_id
            try:
                while True:
                    self.wait_if_paused(surface.surface_id)
                    with self._lock:
                        if surface.status in _PAUSED_STATUSES or not surface._resume_event.is_set():
                            # Takeover/pause arrived between wait_if_paused() and lock acquisition.
                            # Fail-closed: refuse RUNNING transition and stay paused until Resume.
                            if surface.status in _PAUSED_STATUSES:
                                self._record_ack_locked(surface, "pre_running_guard")
                                self._append_log_locked(
                                    surface,
                                    f"[ownership] Refused RUNNING transition while {surface.status.value}",
                                )
                                surface.updated_at = time.time()
                            continue
                        surface.status = SurfaceStatus.RUNNING
                        surface._worker_active = True
                        if surface.started_at is None:
                            surface.started_at = time.time()
                        surface.updated_at = time.time()
                        break
                result = fn(surface)
                with self._lock:
                    surface._worker_active = False
                    if surface.status in _PAUSED_STATUSES or not surface._resume_event.is_set():
                        # Fail-closed: NEVER overwrite HUMAN_CONTROL / PAUSED_* with COMPLETED.
                        if surface.status in _PAUSED_STATUSES:
                            self._record_ack_locked(surface, surface.worker_ack_by or "worker_exit")
                        self._append_log_locked(
                            surface,
                            f"[ownership] Worker exited while {surface.status.value}; preserving status",
                        )
                        surface.updated_at = time.time()
                    else:
                        surface.result = result
                        surface.status = SurfaceStatus.COMPLETED
                        surface.updated_at = time.time()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    surface._worker_active = False
                    err_text = f"{type(exc).__name__}: {exc}"
                    if surface.status in _PAUSED_STATUSES or not surface._resume_event.is_set():
                        if surface.status in _PAUSED_STATUSES:
                            self._record_ack_locked(surface, surface.worker_ack_by or "worker_exit")
                        self._append_log_locked(
                            surface,
                            f"[ownership] Suppressed FAILED overwrite while {surface.status.value}: {err_text}",
                        )
                        surface.updated_at = time.time()
                    else:
                        surface.error = err_text
                        surface.status = SurfaceStatus.FAILED
                        self._append_log_locked(surface, f"[error] {surface.error}")
                        surface.updated_at = time.time()
            finally:
                with self._lock:
                    surface._worker_active = False
                    self._active_slots.pop(surface.surface_id, None)
                if getattr(self._thread_local, "held_surface_id", None) == surface.surface_id:
                    tracker.release()
                    self._thread_local.held_surface_id = None

        for surface in resolved:
            thread = threading.Thread(
                target=_execute,
                args=(surface,),
                name=f"ghost-hands-{surface.surface_id}",
                daemon=True,
            )
            threads.append(thread)
            thread.start()

        for thread in threads:
            thread.join()

        return {surface.surface_id: surface for surface in resolved}

    def _governor_snapshot(self) -> dict[str, Any]:
        if hasattr(self.governor, "snapshot"):
            snap = self.governor.snapshot()
            if isinstance(snap, dict):
                return snap
        decision = self.governor.evaluate()
        if hasattr(decision, "to_dict"):
            return decision.to_dict()
        if isinstance(decision, dict):
            return decision
        return {"current_concurrency": decision}

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of governor telemetry and all surfaces."""
        with self._lock:
            status_counts: dict[str, int] = {status.value: 0 for status in SurfaceStatus}
            serialized: list[dict[str, Any]] = []
            for surface in self._surfaces.values():
                status_counts[surface.status.value] = status_counts.get(surface.status.value, 0) + 1
                serialized.append(surface.to_dict())
            return {
                "governor": self._governor_snapshot(),
                "surface_count": len(serialized),
                "status_counts": status_counts,
                "surfaces": serialized,
            }


_MOSAIC_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Ghost Hands Watchable Mosaic</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #0b0e14;
      --panel: #131822;
      --border: #252f42;
      --text: #e6edf7;
      --muted: #8fa1bf;
      --accent: #38bdf8;
      --ok: #22c55e;
      --warn: #f59e0b;
      --err: #ef4444;
      --human: #a855f7;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
    }
    header {
      position: sticky;
      top: 0;
      z-index: 10;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 12px 18px;
      background: rgba(11, 14, 20, 0.94);
      border-bottom: 1px solid var(--border);
    }
    .brand { font-weight: 700; font-size: 16px; letter-spacing: 0.02em; }
    .telemetry {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      font-size: 12px;
      color: var(--muted);
    }
    .pill {
      padding: 4px 10px;
      border-radius: 999px;
      background: var(--panel);
      border: 1px solid var(--border);
    }
    main {
      padding: 18px;
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
      gap: 16px;
    }
    .tile {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .tile-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .tile-id { font-weight: 600; font-size: 14px; }
    .badges { display: flex; gap: 6px; flex-wrap: wrap; }
    .badge {
      font-size: 11px;
      padding: 2px 8px;
      border-radius: 999px;
      border: 1px solid var(--border);
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }
    .status-running { color: var(--accent); border-color: var(--accent); }
    .status-completed { color: var(--ok); border-color: var(--ok); }
    .status-paused_tier_b, .status-paused_user { color: var(--warn); border-color: var(--warn); }
    .status-human_control { color: var(--human); border-color: var(--human); }
    .status-failed { color: var(--err); border-color: var(--err); }
    .banner {
      padding: 8px 10px;
      border-radius: 8px;
      background: rgba(245, 158, 11, 0.14);
      border: 1px solid var(--warn);
      color: #fde68a;
      font-size: 12px;
    }
    .preview {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12px;
      background: #0d121a;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px;
      min-height: 44px;
      white-space: pre-wrap;
      word-break: break-word;
    }
    .logs {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 11px;
      color: var(--muted);
      background: #090c12;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px 8px;
      max-height: 110px;
      overflow-y: auto;
      white-space: pre-wrap;
    }
    .controls { display: flex; gap: 8px; flex-wrap: wrap; }
    button {
      cursor: pointer;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px 10px;
      font-size: 12px;
      background: #1b2433;
      color: var(--text);
    }
    button:hover { border-color: var(--accent); }
  </style>
</head>
<body>
  <header>
    <div class="brand">Ghost Hands Watchable Mosaic</div>
    <div class="telemetry" id="telemetry"></div>
  </header>
  <main id="grid"></main>
  <script>
    const params = new URLSearchParams(window.location.search);
    const token = params.get("token") || "";
    const authHeaders = token ? { "Authorization": "Bearer " + token } : {};

    function esc(value) {
      return String(value ?? "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;");
    }

    async function action(surfaceId, op) {
      await fetch("/api/surfaces/" + encodeURIComponent(surfaceId) + "/" + op, {
        method: "POST",
        headers: authHeaders
      });
      await refresh();
    }

    async function refresh() {
      const res = await fetch("/api/state", { headers: authHeaders });
      if (!res.ok) return;
      const data = await res.json();
      const gov = data.governor || {};
      const conc = gov.current_concurrency ?? gov.concurrency ?? "-";
      document.getElementById("telemetry").innerHTML =
        `<span class="pill">AIMD Concurrency: <strong>${esc(conc)}</strong></span>` +
        `<span class="pill">Surfaces: <strong>${esc(data.surface_count)}</strong></span>` +
        `<span class="pill">Running: <strong>${esc((data.status_counts || {}).running || 0)}</strong></span>` +
        `<span class="pill">Tier-B Paused: <strong>${esc((data.status_counts || {}).paused_tier_b || 0)}</strong></span>`;

      const grid = document.getElementById("grid");
      grid.innerHTML = (data.surfaces || []).map((s) => {
        const banner = s.status === "paused_tier_b"
          ? `<div class="banner">Tier-B Wall: ${esc(s.tier_b_wall_reason || "awaiting human review")}</div>`
          : "";
        const logs = (s.logs || []).slice(-8).join("\\n");
        return `<section class="tile" data-surface="${esc(s.surface_id)}">
          <div class="tile-header">
            <div class="tile-id">${esc(s.surface_id)}</div>
            <div class="badges">
              <span class="badge">${esc(s.kind)}</span>
              <span class="badge status-${esc(s.status)}">${esc(s.status)}</span>
            </div>
          </div>
          ${banner}
          <div class="preview">${esc(s.preview_text)}</div>
          <div class="logs">${esc(logs)}</div>
          <div class="controls">
            <button onclick="action('${esc(s.surface_id)}', 'pause')">Pause</button>
            <button onclick="action('${esc(s.surface_id)}', 'take-control')">Take Control</button>
            <button onclick="action('${esc(s.surface_id)}', 'resume')">Resume</button>
          </div>
        </section>`;
      }).join("");
    }

    refresh();
    setInterval(refresh, 1000);
  </script>
</body>
</html>
"""


class WatchableMosaicServer:
    """Loopback-only authenticated HTTP server exposing the Watchable Mosaic UI."""

    def __init__(
        self,
        orchestrator: GhostHandsSwarmOrchestrator,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        token: str | None = None,
    ) -> None:
        if host != "127.0.0.1":
            raise ValueError(f"WatchableMosaicServer must bind strictly to 127.0.0.1, got {host!r}")
        self._orchestrator = orchestrator
        self._host = host
        self._requested_port = int(port)
        self._token = token if token is not None else secrets.token_urlsafe(32)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return self._requested_port

    @property
    def token(self) -> str:
        return self._token

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?token={self.token}"

    def _is_authorized(self, handler: BaseHTTPRequestHandler, query: dict[str, list[str]]) -> bool:
        auth_header = handler.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            candidate = auth_header[7:].strip()
            if hmac.compare_digest(candidate, self._token):
                return True
        query_tokens = query.get("token")
        return bool(query_tokens and hmac.compare_digest(query_tokens[0], self._token))

    def _send_json(
        self,
        handler: BaseHTTPRequestHandler,
        status: int,
        payload: dict[str, Any],
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        mosaic = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if not mosaic._is_authorized(self, query):
                    mosaic._send_json(self, HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                    return
                if parsed.path == "/":
                    body = _MOSAIC_HTML.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parsed.path == "/api/state":
                    mosaic._send_json(self, HTTPStatus.OK, mosaic._orchestrator.snapshot())
                    return
                mosaic._send_json(self, HTTPStatus.NOT_FOUND, {"error": "not_found"})

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if not mosaic._is_authorized(self, query):
                    mosaic._send_json(self, HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                    return
                parts = [unquote(part) for part in parsed.path.strip("/").split("/") if part]
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "surfaces":
                    surface_id, action = parts[2], parts[3]
                    if mosaic._orchestrator.get_surface(surface_id) is None:
                        mosaic._send_json(
                            self,
                            HTTPStatus.NOT_FOUND,
                            {"error": "surface_not_found", "surface_id": surface_id},
                        )
                        return
                    if action == "pause":
                        surface = mosaic._orchestrator.pause_surface(surface_id)
                        mosaic._send_json(self, HTTPStatus.OK, surface.to_dict())
                        return
                    if action == "take-control":
                        surface = mosaic._orchestrator.take_control(surface_id)
                        http_status = (
                            HTTPStatus.OK
                            if surface.control_transfer_completed
                            else HTTPStatus.ACCEPTED
                        )
                        mosaic._send_json(self, http_status, surface.to_dict())
                        return
                    if action == "ack-suspension":
                        worker_id = "worker"
                        epoch: int | None = None
                        raw_len = self.headers.get("Content-Length")
                        if raw_len:
                            try:
                                length = int(raw_len)
                                if length > 0:
                                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                                    if isinstance(payload, dict):
                                        worker_id = str(payload.get("worker_id", "worker"))
                                        if payload.get("epoch") is not None:
                                            epoch = int(payload["epoch"])
                            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                                mosaic._send_json(
                                    self,
                                    HTTPStatus.BAD_REQUEST,
                                    {"error": f"invalid_json: {exc}"},
                                )
                                return
                        try:
                            surface = mosaic._orchestrator.acknowledge_suspension(
                                surface_id,
                                worker_id=worker_id,
                                epoch=epoch,
                            )
                        except ValueError as exc:
                            mosaic._send_json(
                                self,
                                HTTPStatus.CONFLICT,
                                {"error": str(exc), "surface_id": surface_id},
                            )
                            return
                        mosaic._send_json(self, HTTPStatus.OK, surface.to_dict())
                        return
                    if action == "resume":
                        surface = mosaic._orchestrator.resume_surface(surface_id)
                        mosaic._send_json(self, HTTPStatus.OK, surface.to_dict())
                        return
                mosaic._send_json(self, HTTPStatus.NOT_FOUND, {"error": "not_found"})

        return _Handler

    def start(self) -> WatchableMosaicServer:
        """Start the loopback HTTP server on a daemon thread."""
        if self._server is not None:
            return self
        self._server = ThreadingHTTPServer((self._host, self._requested_port), self._build_handler())
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="ghost-hands-mosaic-server",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        """Shut down the HTTP server and release its listening socket."""
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=2.0)

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        self.stop()
