"""Operator control plane for the Fractalpus swarm cockpit.

Provides thread-safe, stdlib-only persistence for:
- active worker leases (``leases.json``),
- atomic kill switch (``kill_switch.json``),
- live concurrency / effort throttle (``throttle.json``),
- two-phase rollback with active-worker ``409 Conflict`` guard
  (``checkpoints.json``, ``rollbacks.jsonl``),
- append-only operator directive queue (``directives.jsonl``), and
- pure in-memory, ephemeral blast-radius graph traversal (zero disk writes).
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

VALID_EFFORT_LEVELS = frozenset({"low", "medium", "high", "auto"})
VALID_PRIORITIES = frozenset({"low", "normal", "high", "urgent"})

DEFAULT_THROTTLE: dict[str, Any] = {
    "max_concurrency": 4,
    "effort_level": "auto",
    "actor": "system",
    "updated_at": None,
}


def _atomic_write_json(target: Path, payload: Any) -> None:
    """Write *payload* as JSON atomically via temp file + fsync + ``os.replace``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _append_jsonl(target: Path, record: dict[str, Any]) -> None:
    """Append a single JSON object line to *target* with flush + fsync."""
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True) + "\n"
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def _read_json(target: Path, default: Any) -> Any:
    """Read JSON from *target*, returning *default* when the file is missing."""
    if not target.exists():
        return default
    with open(target, "r", encoding="utf-8") as handle:
        return json.load(handle)


class ControlPlane:
    """Thread-safe control plane backed by atomic JSON/JSONL files."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        event_bus: Any | None = None,
        state_index: Any | None = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.event_bus = event_bus
        self.state_index = state_index
        self._lock = threading.RLock()
        self._preview_tokens: dict[str, str] = {}

        self._leases_path = self.state_dir / "leases.json"
        self._kill_switch_path = self.state_dir / "kill_switch.json"
        self._throttle_path = self.state_dir / "throttle.json"
        self._checkpoints_path = self.state_dir / "checkpoints.json"
        self._rollbacks_path = self.state_dir / "rollbacks.jsonl"
        self._directives_path = self.state_dir / "directives.jsonl"

    # ------------------------------------------------------------------
    # Active worker leases (leases.json)
    # ------------------------------------------------------------------

    def _load_leases_unlocked(self) -> dict[str, dict[str, Any]]:
        try:
            raw = _read_json(self._leases_path, {})
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _prune_expired_unlocked(
        self, leases: dict[str, dict[str, Any]], now: float
    ) -> bool:
        expired = [
            worker_id
            for worker_id, record in leases.items()
            if not isinstance(record, dict)
            or float(record.get("expires_at", 0.0)) <= now
        ]
        for worker_id in expired:
            del leases[worker_id]
        return bool(expired)

    def acquire_lease(
        self, worker_id: str, lane_id: str, ttl_s: float = 300.0
    ) -> dict[str, Any]:
        """Acquire or renew a worker lease for *ttl_s* seconds."""
        if isinstance(ttl_s, bool) or ttl_s <= 0:
            raise ValueError("ttl_s must be greater than 0")
        now = time.time()
        record: dict[str, Any] = {
            "worker_id": worker_id,
            "lane_id": lane_id,
            "acquired_at": now,
            "expires_at": now + float(ttl_s),
        }
        with self._lock:
            leases = self._load_leases_unlocked()
            self._prune_expired_unlocked(leases, now)
            leases[worker_id] = record
            _atomic_write_json(self._leases_path, leases)
        return dict(record)

    def release_lease(self, worker_id: str) -> bool:
        """Release a worker lease. Returns ``True`` if an active lease existed."""
        now = time.time()
        with self._lock:
            leases = self._load_leases_unlocked()
            self._prune_expired_unlocked(leases, now)
            existed = leases.pop(worker_id, None) is not None
            _atomic_write_json(self._leases_path, leases)
        return existed

    def active_leases(self) -> list[dict[str, Any]]:
        """Return all non-expired worker leases sorted by ``worker_id``."""
        now = time.time()
        with self._lock:
            leases = self._load_leases_unlocked()
            if self._prune_expired_unlocked(leases, now):
                _atomic_write_json(self._leases_path, leases)
            return [dict(leases[k]) for k in sorted(leases)]

    # ------------------------------------------------------------------
    # Atomic kill switch (kill_switch.json)
    # ------------------------------------------------------------------

    def trigger_kill(
        self, reason: str, *, actor: str = "operator", scope: str = "all"
    ) -> dict[str, Any]:
        """Activate the kill switch atomically."""
        payload: dict[str, Any] = {
            "active": True,
            "reason": reason,
            "actor": actor,
            "scope": scope,
            "triggered_at": time.time(),
        }
        with self._lock:
            _atomic_write_json(self._kill_switch_path, payload)
        return dict(payload)

    def is_killed(self) -> bool:
        """Return kill-switch status; fails closed (``True``) on corrupt file."""
        with self._lock:
            if not self._kill_switch_path.exists():
                return False
            try:
                data = _read_json(self._kill_switch_path, {})
            except (OSError, json.JSONDecodeError):
                return True
            if not isinstance(data, dict):
                return True
            return bool(data.get("active", False))

    def clear_kill(self) -> dict[str, Any]:
        """Deactivate the kill switch atomically."""
        payload: dict[str, Any] = {
            "active": False,
            "cleared_at": time.time(),
        }
        with self._lock:
            _atomic_write_json(self._kill_switch_path, payload)
        return dict(payload)

    # ------------------------------------------------------------------
    # Live concurrency / effort throttle (throttle.json)
    # ------------------------------------------------------------------

    def get_throttle(self) -> dict[str, Any]:
        """Return the current throttle configuration (defaults when unset)."""
        with self._lock:
            try:
                data = _read_json(self._throttle_path, None)
            except (OSError, json.JSONDecodeError):
                data = None
            if not isinstance(data, dict):
                return dict(DEFAULT_THROTTLE)
            merged = dict(DEFAULT_THROTTLE)
            merged.update(data)
            return merged

    def set_throttle(
        self,
        *,
        max_concurrency: int | None = None,
        effort_level: str | None = None,
        actor: str = "operator",
    ) -> dict[str, Any]:
        """Update and persist concurrency and/or effort throttle settings."""
        if max_concurrency is not None:
            if isinstance(max_concurrency, bool) or not isinstance(
                max_concurrency, int
            ) or max_concurrency < 1:
                raise ValueError("max_concurrency must be an integer >= 1")
        if effort_level is not None and effort_level not in VALID_EFFORT_LEVELS:
            raise ValueError(
                f"effort_level must be one of {sorted(VALID_EFFORT_LEVELS)}"
            )
        with self._lock:
            current = self.get_throttle()
            if max_concurrency is not None:
                current["max_concurrency"] = max_concurrency
            if effort_level is not None:
                current["effort_level"] = effort_level
            current["actor"] = actor
            current["updated_at"] = time.time()
            _atomic_write_json(self._throttle_path, current)
            return dict(current)

    # ------------------------------------------------------------------
    # Two-phase rollback + active-worker 409 Conflict guard
    # ------------------------------------------------------------------

    def _load_checkpoints_unlocked(self) -> dict[str, dict[str, Any]]:
        try:
            raw = _read_json(self._checkpoints_path, {})
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def register_checkpoint(
        self,
        checkpoint_id: str,
        files: list[str],
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Register a named rollback checkpoint."""
        record: dict[str, Any] = {
            "checkpoint_id": checkpoint_id,
            "files": list(files),
            "metadata": dict(metadata) if metadata is not None else {},
            "created_at": time.time(),
        }
        with self._lock:
            checkpoints = self._load_checkpoints_unlocked()
            checkpoints[checkpoint_id] = record
            _atomic_write_json(self._checkpoints_path, checkpoints)
        return dict(record)

    def rollback_preview(self, target_checkpoint: str) -> dict[str, Any]:
        """Prepare a rollback preview without mutating checkpoints or logs."""
        with self._lock:
            checkpoints = self._load_checkpoints_unlocked()
            if target_checkpoint not in checkpoints:
                raise KeyError(f"Unknown checkpoint: {target_checkpoint}")
            cp = checkpoints[target_checkpoint]
            active = self.active_leases()
            token = secrets.token_hex(16)
            self._preview_tokens[token] = target_checkpoint
            return {
                "preview_token": token,
                "target_checkpoint": target_checkpoint,
                "affected_files": list(cp.get("files", [])),
                "active_workers": active,
                "can_apply": len(active) == 0,
                "conflict_reason": "active_worker_conflict" if active else None,
            }

    def rollback_apply(
        self, target_checkpoint: str, preview_token: str | None = None
    ) -> tuple[int, dict[str, Any]]:
        """Apply a rollback if no active worker leases conflict."""
        with self._lock:
            active = self.active_leases()
            if active:
                return (
                    409,
                    {
                        "error": "active_worker_conflict",
                        "active_workers": active,
                        "mutated": False,
                    },
                )
            checkpoints = self._load_checkpoints_unlocked()
            if target_checkpoint not in checkpoints:
                return (
                    404,
                    {
                        "error": "checkpoint_not_found",
                        "target_checkpoint": target_checkpoint,
                        "mutated": False,
                    },
                )
            if preview_token is not None:
                expected_cp = self._preview_tokens.get(preview_token)
                if expected_cp != target_checkpoint:
                    return (
                        409,
                        {
                            "error": "invalid_preview_token",
                            "target_checkpoint": target_checkpoint,
                            "mutated": False,
                        },
                    )
                del self._preview_tokens[preview_token]

            cp = checkpoints[target_checkpoint]
            now = time.time()
            affected = list(cp.get("files", []))
            _append_jsonl(
                self._rollbacks_path,
                {
                    "target_checkpoint": target_checkpoint,
                    "affected_files": affected,
                    "rolled_back_at": now,
                    "preview_token_used": preview_token is not None,
                },
            )
            return (
                200,
                {
                    "status": "rolled_back",
                    "target_checkpoint": target_checkpoint,
                    "affected_files": affected,
                    "mutated": True,
                    "rolled_back_at": now,
                },
            )

    # ------------------------------------------------------------------
    # Append-only operator directive queue (directives.jsonl)
    # ------------------------------------------------------------------

    def append_directive(
        self,
        text: str,
        *,
        target_lane: str = "all",
        priority: str = "normal",
        actor: str = "operator",
    ) -> dict[str, Any]:
        """Append a validated operator directive to ``directives.jsonl``."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("directive text must be non-empty")
        if priority not in VALID_PRIORITIES:
            raise ValueError(f"priority must be one of {sorted(VALID_PRIORITIES)}")
        record: dict[str, Any] = {
            "id": secrets.token_hex(8),
            "text": text,
            "target_lane": target_lane,
            "priority": priority,
            "actor": actor,
            "created_at": time.time(),
        }
        with self._lock:
            _append_jsonl(self._directives_path, record)
        return dict(record)

    def list_directives(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return the last *limit* valid directives in chronological order."""
        if limit <= 0:
            return []
        with self._lock:
            if not self._directives_path.exists():
                return []
            items: list[dict[str, Any]] = []
            with open(self._directives_path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict):
                        items.append(parsed)
            return items[-limit:]

    # ------------------------------------------------------------------
    # On-demand ephemeral blast-radius graph (ZERO disk writes)
    # ------------------------------------------------------------------

    def compute_impact_graph(
        self,
        edges: dict[str, list[str]] | None = None,
        root: str | None = None,
    ) -> dict[str, Any]:
        """Pure in-memory BFS blast-radius traversal with cycle protection."""
        normalized_edges: dict[str, list[str]] = {}
        nodes: set[str] = set()
        if edges:
            for src, targets in edges.items():
                nodes.add(src)
                target_list = list(targets)
                normalized_edges[src] = target_list
                nodes.update(target_list)
        if root is not None:
            nodes.add(root)

        depth_map: dict[str, int] = {}
        if root is not None:
            depth_map[root] = 0
            queue: deque[str] = deque([root])
            while queue:
                current = queue.popleft()
                next_depth = depth_map[current] + 1
                for neighbor in normalized_edges.get(current, ()):
                    if neighbor not in depth_map:
                        depth_map[neighbor] = next_depth
                        queue.append(neighbor)

        return {
            "nodes": sorted(nodes),
            "edges": normalized_edges,
            "root": root,
            "impacted": sorted(depth_map.keys()),
            "depth_map": depth_map,
            "ephemeral": True,
        }
