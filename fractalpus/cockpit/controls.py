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

import errno
import hashlib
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


class LeaseStateError(RuntimeError):
    """Raised when leases.json cannot be read, parsed, or validated."""


_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[Path, threading.RLock] = {}
_THREAD_LOCAL = threading.local()


class _CrossProcessLock:
    """Reentrant thread + cross-process lock backed by an OS file lock."""

    def __init__(self, lock_path: Path, timeout_s: float = 10.0) -> None:
        self.lock_path = lock_path.resolve()
        self.timeout_s = float(timeout_s)

    def _get_process_lock(self) -> threading.RLock:
        with _PROCESS_LOCKS_GUARD:
            lock = _PROCESS_LOCKS.get(self.lock_path)
            if lock is None:
                lock = threading.RLock()
                _PROCESS_LOCKS[self.lock_path] = lock
            return lock

    def _acquire_file_lock(self) -> int:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                deadline = time.monotonic() + self.timeout_s
                while True:
                    os.lseek(fd, 0, os.SEEK_SET)
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as exc:
                        if (
                            exc.errno not in (errno.EACCES, errno.EDEADLK)
                            or time.monotonic() >= deadline
                        ):
                            raise
                        time.sleep(0.01)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _release_file_lock(self, fd: int) -> None:
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> _CrossProcessLock:
        proc_lock = self._get_process_lock()
        proc_lock.acquire()
        try:
            depths: dict[Path, int] | None = getattr(_THREAD_LOCAL, "depths", None)
            if depths is None:
                depths = {}
                _THREAD_LOCAL.depths = depths
            fds: dict[Path, int] | None = getattr(_THREAD_LOCAL, "fds", None)
            if fds is None:
                fds = {}
                _THREAD_LOCAL.fds = fds

            depth = depths.get(self.lock_path, 0)
            if depth == 0:
                fds[self.lock_path] = self._acquire_file_lock()
            depths[self.lock_path] = depth + 1
            return self
        except BaseException:
            proc_lock.release()
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        proc_lock = self._get_process_lock()
        try:
            depths: dict[Path, int] = _THREAD_LOCAL.depths
            fds: dict[Path, int] = _THREAD_LOCAL.fds
            depth = depths.get(self.lock_path, 1) - 1
            if depth <= 0:
                depths.pop(self.lock_path, None)
                fd = fds.pop(self.lock_path, None)
                if fd is not None:
                    self._release_file_lock(fd)
            else:
                depths[self.lock_path] = depth
        finally:
            proc_lock.release()


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """Write raw *data* atomically via temp file + fsync + ``os.replace``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(data)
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
        self._lock = _CrossProcessLock(self.state_dir / ".control_plane.lock")
        self._preview_tokens: dict[str, str] = {}

        self._leases_path = self.state_dir / "leases.json"
        self._kill_switch_path = self.state_dir / "kill_switch.json"
        self._throttle_path = self.state_dir / "throttle.json"
        self._checkpoints_path = self.state_dir / "checkpoints.json"
        self._rollbacks_path = self.state_dir / "rollbacks.jsonl"
        self._directives_path = self.state_dir / "directives.jsonl"
        self._snapshots_dir = self.state_dir / "checkpoint_snapshots"

    # ------------------------------------------------------------------
    # Active worker leases (leases.json)
    # ------------------------------------------------------------------

    def _load_leases_unlocked(self) -> dict[str, dict[str, Any]]:
        if not self._leases_path.exists():
            return {}
        try:
            raw = _read_json(self._leases_path, {})
        except (OSError, json.JSONDecodeError) as exc:
            raise LeaseStateError(f"Failed to read leases state: {exc}") from exc
        if not isinstance(raw, dict):
            raise LeaseStateError("Leases state must be a JSON object")
        for worker_id, record in raw.items():
            if not isinstance(record, dict):
                raise LeaseStateError(f"Malformed lease record for {worker_id!r}")
            exp = record.get("expires_at")
            if not isinstance(exp, (int, float)) or isinstance(exp, bool):
                raise LeaseStateError(f"Malformed lease record for {worker_id!r}")
        return raw

    def _prune_expired_unlocked(
        self, leases: dict[str, dict[str, Any]], now: float
    ) -> bool:
        expired = [
            worker_id
            for worker_id, record in leases.items()
            if float(record["expires_at"]) <= now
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
        """Register a named rollback checkpoint and capture file snapshots."""
        cp_hash = hashlib.sha256(checkpoint_id.encode("utf-8")).hexdigest()[:16]
        snap_dir = self._snapshots_dir / cp_hash
        with self._lock:
            snapshots: list[dict[str, Any]] = []
            for idx, raw_path in enumerate(files):
                p = Path(raw_path)
                if p.exists() and p.is_file():
                    blob_path = snap_dir / f"{idx}.blob"
                    _atomic_write_bytes(blob_path, p.read_bytes())
                    snapshots.append(
                        {
                            "original_path": str(raw_path),
                            "resolved_path": str(p.resolve()),
                            "existed": True,
                            "snapshot_file": str(blob_path.relative_to(self.state_dir)),
                        }
                    )
                elif not p.exists():
                    snapshots.append(
                        {
                            "original_path": str(raw_path),
                            "resolved_path": str(p.resolve()),
                            "existed": False,
                            "snapshot_file": None,
                        }
                    )

            record: dict[str, Any] = {
                "checkpoint_id": checkpoint_id,
                "files": list(files),
                "snapshots": snapshots,
                "metadata": dict(metadata) if metadata is not None else {},
                "created_at": time.time(),
            }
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
            try:
                active = self.active_leases()
            except LeaseStateError as exc:
                return {
                    "preview_token": None,
                    "target_checkpoint": target_checkpoint,
                    "affected_files": list(cp.get("files", [])),
                    "active_workers": [],
                    "can_apply": False,
                    "conflict_reason": "lease_state_corrupt",
                    "lease_error": str(exc),
                }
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
            try:
                active = self.active_leases()
            except LeaseStateError as exc:
                return (
                    409,
                    {
                        "error": "lease_state_corrupt",
                        "detail": str(exc),
                        "mutated": False,
                    },
                )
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

            cp = checkpoints[target_checkpoint]
            if "snapshots" not in cp:
                return (
                    409,
                    {
                        "error": "checkpoint_has_no_snapshots",
                        "target_checkpoint": target_checkpoint,
                        "mutated": False,
                    },
                )

            snapshots = cp["snapshots"]
            pending_restores: list[tuple[dict[str, Any], bytes]] = []
            for entry in snapshots:
                if not entry.get("existed"):
                    continue
                snap_rel = entry.get("snapshot_file")
                if not snap_rel:
                    return (
                        500,
                        {
                            "error": "checkpoint_snapshot_missing",
                            "target_checkpoint": target_checkpoint,
                            "mutated": False,
                        },
                    )
                blob_path = self.state_dir / snap_rel
                if not blob_path.exists() or not blob_path.is_file():
                    return (
                        500,
                        {
                            "error": "checkpoint_snapshot_missing",
                            "target_checkpoint": target_checkpoint,
                            "mutated": False,
                        },
                    )
                try:
                    blob_bytes = blob_path.read_bytes()
                except OSError:
                    return (
                        500,
                        {
                            "error": "checkpoint_snapshot_missing",
                            "target_checkpoint": target_checkpoint,
                            "mutated": False,
                        },
                    )
                pending_restores.append((entry, blob_bytes))

            restored_files: list[str] = []
            for entry, blob_bytes in pending_restores:
                _atomic_write_bytes(Path(entry["resolved_path"]), blob_bytes)
                restored_files.append(entry["original_path"])

            removed_files: list[str] = []
            for entry in snapshots:
                if entry.get("existed"):
                    continue
                target_path = Path(entry["resolved_path"])
                if target_path.exists() and target_path.is_file():
                    target_path.unlink()
                    removed_files.append(entry["original_path"])

            if preview_token is not None:
                self._preview_tokens.pop(preview_token, None)

            now = time.time()
            affected = list(cp.get("files", []))
            _append_jsonl(
                self._rollbacks_path,
                {
                    "target_checkpoint": target_checkpoint,
                    "affected_files": affected,
                    "restored_files": restored_files,
                    "removed_files": removed_files,
                    "rolled_back_at": now,
                    "preview_token_used": preview_token is not None,
                },
            )
            did_mutate = bool(restored_files or removed_files)
            return (
                200,
                {
                    "status": "rolled_back" if did_mutate else "noop",
                    "target_checkpoint": target_checkpoint,
                    "affected_files": affected,
                    "restored_files": restored_files,
                    "removed_files": removed_files,
                    "mutated": did_mutate,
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
