"""depot://org/self-cleaning-lease — Zero-zombie lease lifecycle & shift-card archive engine."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_LOGGER = logging.getLogger(__name__)

_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCK_DEPTH = threading.local()

_WIN_RETRY_ERRS = (5, 32)
_MAX_IO_RETRIES = 12
_LOCK_STALE_SECONDS = 30.0


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_process_lock(key: str) -> threading.RLock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[key] = lock
        return lock


def _is_retryable_fs_error(exc: OSError) -> bool:
    return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in _WIN_RETRY_ERRS


def _atomic_replace(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    last_exc: OSError | None = None
    for attempt in range(_MAX_IO_RETRIES):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if not _is_retryable_fs_error(exc):
                raise
            last_exc = exc
            time.sleep(0.01 * (attempt + 1))
    if last_exc is not None:
        raise last_exc


def _safe_unlink(path: Path) -> None:
    for attempt in range(_MAX_IO_RETRIES):
        try:
            path.unlink()
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if not _is_retryable_fs_error(exc):
                raise
            time.sleep(0.01 * (attempt + 1))


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(dict(payload), handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        _atomic_replace(tmp_path, path)
        tmp_path = None
        return path
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                _safe_unlink(tmp_path)
            except OSError:
                pass


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def _read_lock_token(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _try_reclaim_stale_lock(lock_file: Path, stale_seconds: float) -> bool:
    """Safely reclaim a stale lockfile using a sidecar guard and identity/token re-check."""
    try:
        st_before = lock_file.stat()
    except OSError:
        return False
    if (time.time() - st_before.st_mtime) <= stale_seconds:
        return False
    initial_token = _read_lock_token(lock_file)
    if initial_token is None:
        return False

    reclaim_file = lock_file.with_name(f"{lock_file.name}.reclaim")
    reclaim_token = f"{os.getpid()}:{uuid.uuid4().hex}:{time.time():.6f}\n"
    try:
        rfd = os.open(str(reclaim_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            os.write(rfd, reclaim_token.encode("utf-8"))
        finally:
            os.close(rfd)
    except FileExistsError:
        return False
    except OSError as exc:
        _LOGGER.warning("Failed to create reclaim guard %s: %s", reclaim_file, exc)
        return False

    try:
        try:
            st_after = lock_file.stat()
        except OSError:
            return False
        if (time.time() - st_after.st_mtime) <= stale_seconds:
            return False
        if (st_after.st_ino, st_after.st_dev) != (st_before.st_ino, st_before.st_dev):
            return False
        current_token = _read_lock_token(lock_file)
        if current_token != initial_token:
            return False
        _safe_unlink(lock_file)
        return True
    except OSError as exc:
        _LOGGER.warning("Failed to reclaim stale lock %s: %s", lock_file, exc)
        return False
    finally:
        if _read_lock_token(reclaim_file) == reclaim_token:
            try:
                _safe_unlink(reclaim_file)
            except OSError as exc:
                _LOGGER.warning("Failed to release reclaim guard %s: %s", reclaim_file, exc)


@contextmanager
def _ledger_lock(ops_dir: Path):
    """Reentrant in-process + cross-process atomic lockfile for the lease ledger."""
    key = str(ops_dir.resolve())
    proc_lock = _get_process_lock(key)
    lock_file = ops_dir / "leases" / ".lease.lock"
    depths: dict[str, int] = getattr(_THREAD_LOCK_DEPTH, "depths", None)
    if depths is None:
        depths = {}
        _THREAD_LOCK_DEPTH.depths = depths

    with proc_lock:
        current_depth = depths.get(key, 0)
        acquired_file = False
        lock_token: str | None = None
        if current_depth == 0:
            lock_file.parent.mkdir(parents=True, exist_ok=True)
            deadline = time.monotonic() + 5.0
            while True:
                candidate_token = f"{os.getpid()}:{uuid.uuid4().hex}:{time.time():.6f}\n"
                try:
                    fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    try:
                        os.write(fd, candidate_token.encode("utf-8"))
                    finally:
                        os.close(fd)
                    acquired_file = True
                    lock_token = candidate_token
                    break
                except FileExistsError:
                    if _try_reclaim_stale_lock(lock_file, _LOCK_STALE_SECONDS):
                        continue
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out acquiring lease ledger lock: {lock_file}")
                    time.sleep(0.01)
        depths[key] = current_depth + 1
        try:
            yield
        finally:
            depths[key] = max(0, depths.get(key, 1) - 1)
            if acquired_file and lock_token is not None and _read_lock_token(lock_file) == lock_token:
                try:
                    _safe_unlink(lock_file)
                except OSError as exc:
                    _LOGGER.warning("Failed to release lease ledger lock %s: %s", lock_file, exc)


def _sanitize_cid(cid: str) -> str:
    clean = str(cid or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean:
        raise ValueError(f"Invalid conversation id: {cid!r}")
    return clean


def _is_manifest_filename(filename: str) -> bool:
    lower = filename.lower()
    return lower.endswith(".json") and ("manifest" in lower or "registry" in lower)


def is_shift_card_payload(data: Any) -> bool:
    """Return True only for real shift-card dicts, rejecting non-shift manifests."""
    if not isinstance(data, dict):
        return False
    if isinstance(data.get("conversations"), list) and not data.get("conversation_id"):
        return False
    cid = data.get("conversation_id") or data.get("cid")
    return isinstance(cid, str) and bool(cid.strip())


def reject_non_shift_in_active_dir(path: Path | str, payload: Any) -> None:
    """Raise ValueError if a manifest/registry or non-shift payload targets shifts/active/."""
    target = Path(path)
    if _is_manifest_filename(target.name):
        raise ValueError(f"Non-shift manifest filename rejected in active shifts dir: {target.name}")
    if not is_shift_card_payload(payload):
        raise ValueError(f"Non-shift payload rejected in active shifts dir: {target.name}")


def resolve_manifest_path(ops_dir: Path | str, filename: str) -> Path:
    """Route non-shift manifests/registries strictly into <ops_dir>/manifests/<filename>."""
    name = str(filename or "").strip()
    if not name or "/" in name or "\\" in name or ".." in name or ":" in name:
        raise ValueError(f"Invalid manifest filename: {filename!r}")
    return Path(ops_dir) / "manifests" / name


def active_shift_card_path(shifts_dir: Path | str, cid: str) -> Path:
    return Path(shifts_dir) / "active" / f"{_sanitize_cid(cid)}.json"


def archive_shift_card_path(shifts_dir: Path | str, cid: str) -> Path:
    return Path(shifts_dir) / "archive" / f"{_sanitize_cid(cid)}.json"


def write_active_shift_card(
    shifts_dir: Path | str,
    cid: str,
    payload: Mapping[str, Any],
) -> Path:
    """Validate and atomically write a shift card into shifts/active/<cid>.json."""
    dst = active_shift_card_path(shifts_dir, cid)
    reject_non_shift_in_active_dir(dst, payload)
    return _atomic_write_json(dst, payload)


def transition_shift_card_to_archive(
    shifts_dir: Path | str,
    cid: str,
    retired_fields: Mapping[str, Any] | None = None,
) -> Path | None:
    """Atomically transition shifts/active/<cid>.json (or legacy shifts/<cid>.json) -> shifts/archive/<cid>.json."""
    clean_cid = _sanitize_cid(cid)
    sdir = Path(shifts_dir)
    active_src = sdir / "active" / f"{clean_cid}.json"
    legacy_src = sdir / f"{clean_cid}.json"

    src: Path | None = None
    if active_src.is_file():
        src = active_src
    elif legacy_src.is_file():
        src = legacy_src
    if src is None:
        return None

    data = _read_json_dict(src) or {"conversation_id": clean_cid}
    data["status"] = "retired"
    data["retired_utc"] = _utc_now_iso()
    if retired_fields:
        for key, value in retired_fields.items():
            data[str(key)] = value

    dst = archive_shift_card_path(sdir, clean_cid)
    _atomic_write_json(dst, data)
    for stale in (active_src, legacy_src):
        if stale.is_file():
            _safe_unlink(stale)
    return dst


def list_active_shift_cards(shifts_dir: Path | str) -> list[dict[str, Any]]:
    """Scan ONLY shifts/active/*.json and return strictly valid shift card dicts."""
    active_dir = Path(shifts_dir) / "active"
    if not active_dir.is_dir():
        return []
    cards: list[dict[str, Any]] = []
    for path in sorted(active_dir.glob("*.json")):
        if _is_manifest_filename(path.name):
            continue
        data = _read_json_dict(path)
        if data is not None and is_shift_card_payload(data):
            cards.append(data)
    return cards


def sweep_non_shift_manifests(
    shifts_dir: Path | str,
    manifests_dir: Path | str,
) -> list[str]:
    """Atomically move non-shift manifest/registry JSONs out of shifts/ and shifts/active/."""
    sdir = Path(shifts_dir)
    mdir = Path(manifests_dir)
    moved: list[str] = []
    for scan_dir in (sdir, sdir / "active"):
        if not scan_dir.is_dir():
            continue
        for path in sorted(scan_dir.glob("*.json")):
            if not path.is_file():
                continue
            data = _read_json_dict(path)
            if _is_manifest_filename(path.name) or not is_shift_card_payload(data):
                dst = mdir / path.name
                _atomic_replace(path, dst)
                moved.append(str(dst))
    return moved


def _default_worktree_cleanup(worktree_path: str) -> dict[str, Any]:
    """Safe worktree removal via `git worktree remove` (never rm -rf)."""
    proc = subprocess.run(
        ["git", "worktree", "remove", "--force", str(worktree_path)],
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    return {
        "worktree_path": str(worktree_path),
        "returncode": proc.returncode,
        "stderr": (proc.stderr or "").strip(),
    }


def _default_issue_close(issue_number: int, cid: str) -> dict[str, Any]:
    """Best-effort board transition hook via `fractalpus board`."""
    proc = subprocess.run(
        ["fractalpus", "board", "transition", "--issue", str(issue_number), "--status", "done"],
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    return {
        "issue_number": int(issue_number),
        "cid": cid,
        "returncode": proc.returncode,
        "stderr": (proc.stderr or "").strip(),
    }


@dataclass
class LeaseRecord:
    cid: str
    parent_cid: str | None = None
    children: list[str] = field(default_factory=list)
    issue_number: int | None = None
    worktree_path: str | None = None
    status: str = "active"
    created_utc: str = ""
    released_utc: str | None = None
    rebound_from_cid: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "cid": self.cid,
            "parent_cid": self.parent_cid,
            "children": list(self.children),
            "issue_number": self.issue_number,
            "worktree_path": self.worktree_path,
            "status": self.status,
            "created_utc": self.created_utc,
            "released_utc": self.released_utc,
            "rebound_from_cid": self.rebound_from_cid,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LeaseRecord:
        raw_children = data.get("children")
        children: list[str] = []
        if isinstance(raw_children, list):
            for item in raw_children:
                s = str(item or "").strip()
                if s and s not in children:
                    children.append(s)
        issue_raw = data.get("issue_number")
        issue_num = (
            int(issue_raw)
            if isinstance(issue_raw, int) and not isinstance(issue_raw, bool)
            else None
        )
        return cls(
            cid=str(data.get("cid") or "").strip(),
            parent_cid=str(data["parent_cid"]).strip() if data.get("parent_cid") else None,
            children=children,
            issue_number=issue_num,
            worktree_path=str(data["worktree_path"]) if data.get("worktree_path") else None,
            status=str(data.get("status") or "active"),
            created_utc=str(data.get("created_utc") or ""),
            released_utc=str(data["released_utc"]) if data.get("released_utc") else None,
            rebound_from_cid=str(data["rebound_from_cid"]).strip() if data.get("rebound_from_cid") else None,
        )


class LeaseScope:
    """try/finally context manager guaranteeing cascade release on normal exit or exception."""

    def __init__(
        self,
        manager: LeaseManager,
        cid: str,
        *,
        parent_cid: str | None = None,
        issue_number: int | None = None,
        worktree_path: str | None = None,
        retired_fields: Mapping[str, Any] | None = None,
    ) -> None:
        self._manager = manager
        self._cid = cid
        self._parent_cid = parent_cid
        self._issue_number = issue_number
        self._worktree_path = worktree_path
        self._retired_fields = dict(retired_fields) if retired_fields else None
        self.record: LeaseRecord | None = None
        self.release_receipt: dict[str, Any] | None = None

    def __enter__(self) -> LeaseRecord:
        self.record = self._manager.acquire_lease(
            self._cid,
            parent_cid=self._parent_cid,
            issue_number=self._issue_number,
            worktree_path=self._worktree_path,
        )
        return self.record

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        self.release_receipt = self._manager.release_lease(
            self._cid,
            cascade=True,
            retired_fields=self._retired_fields,
        )
        return False


class LeaseManager:
    """Persistent, atomic, Windows-safe parent->child lease ledger and cascade-retire engine."""

    def __init__(
        self,
        ops_dir: Path | str,
        *,
        shifts_dir: Path | str | None = None,
        worktree_cleanup_fn: Callable[[str], Any] | None = None,
        issue_close_fn: Callable[[int, str], Any] | None = None,
        retire_callback: Callable[[str], Any] | None = None,
    ) -> None:
        self.ops_dir = Path(ops_dir)
        self.shifts_dir = Path(shifts_dir) if shifts_dir is not None else (self.ops_dir / "shifts")
        self.leases_dir = self.ops_dir / "leases"
        self.leases_archive_dir = self.leases_dir / "archive"
        self._worktree_cleanup_fn = worktree_cleanup_fn or _default_worktree_cleanup
        self._issue_close_fn = issue_close_fn or _default_issue_close
        self._retire_callback = retire_callback

    def _active_lease_path(self, cid: str) -> Path:
        return self.leases_dir / f"{_sanitize_cid(cid)}.json"

    def _archive_lease_path(self, cid: str) -> Path:
        return self.leases_archive_dir / f"{_sanitize_cid(cid)}.json"

    def _read_active_lease(self, cid: str) -> LeaseRecord | None:
        path = self._active_lease_path(cid)
        if not path.is_file():
            return None
        data = _read_json_dict(path)
        if data is None:
            return None
        return LeaseRecord.from_dict(data)

    def _write_active_lease(self, record: LeaseRecord) -> Path:
        return _atomic_write_json(self._active_lease_path(record.cid), record.to_dict())

    def acquire_lease(
        self,
        cid: str,
        *,
        parent_cid: str | None = None,
        issue_number: int | None = None,
        worktree_path: str | None = None,
    ) -> LeaseRecord:
        clean_cid = _sanitize_cid(cid)
        clean_parent = _sanitize_cid(parent_cid) if parent_cid else None
        with _ledger_lock(self.ops_dir):
            existing = self._read_active_lease(clean_cid)
            children = list(existing.children) if existing else []
            created_utc = existing.created_utc if (existing and existing.created_utc) else _utc_now_iso()
            record = LeaseRecord(
                cid=clean_cid,
                parent_cid=clean_parent,
                children=children,
                issue_number=issue_number,
                worktree_path=str(worktree_path) if worktree_path else None,
                status="active",
                created_utc=created_utc,
                released_utc=None,
                rebound_from_cid=existing.rebound_from_cid if existing else None,
            )
            self._write_active_lease(record)
            if clean_parent and clean_parent != clean_cid:
                parent_rec = self._read_active_lease(clean_parent)
                if parent_rec is not None and clean_cid not in parent_rec.children:
                    parent_rec.children.append(clean_cid)
                    self._write_active_lease(parent_rec)
            return record

    def has_active_lease(self, cid: str) -> bool:
        """Check whether an active lease file exists in O(1) without acquiring `_ledger_lock`."""
        return self._active_lease_path(_sanitize_cid(cid)).is_file()

    def get_lease(self, cid: str) -> LeaseRecord | None:
        clean_cid = _sanitize_cid(cid)
        with _ledger_lock(self.ops_dir):
            return self._read_active_lease(clean_cid)

    def list_active_leases(self) -> list[LeaseRecord]:
        with _ledger_lock(self.ops_dir):
            if not self.leases_dir.is_dir():
                return []
            records: list[LeaseRecord] = []
            for path in sorted(self.leases_dir.glob("*.json")):
                if not path.is_file():
                    continue
                data = _read_json_dict(path)
                if data is not None and data.get("cid"):
                    records.append(LeaseRecord.from_dict(data))
            return records

    def atomic_rebind(self, child_cid: str, new_parent_cid: str) -> LeaseRecord:
        """Atomically detach child from old parent, attach to new parent, and update shift card."""
        clean_child = _sanitize_cid(child_cid)
        clean_new_parent = _sanitize_cid(new_parent_cid)
        with _ledger_lock(self.ops_dir):
            child_rec = self._read_active_lease(clean_child)
            if child_rec is None or child_rec.status != "active":
                raise KeyError(f"Active lease not found for child_cid={clean_child!r}")
            old_parent = child_rec.parent_cid
            if old_parent and old_parent != clean_new_parent:
                old_parent_rec = self._read_active_lease(old_parent)
                if old_parent_rec is not None and clean_child in old_parent_rec.children:
                    old_parent_rec.children = [c for c in old_parent_rec.children if c != clean_child]
                    self._write_active_lease(old_parent_rec)
            if clean_new_parent != clean_child:
                new_parent_rec = self._read_active_lease(clean_new_parent)
                if new_parent_rec is not None and clean_child not in new_parent_rec.children:
                    new_parent_rec.children.append(clean_child)
                    self._write_active_lease(new_parent_rec)

            child_rec.parent_cid = clean_new_parent
            child_rec.rebound_from_cid = old_parent
            self._write_active_lease(child_rec)

            # Atomically update child's shift card parent_conversation_id (active/ or legacy root).
            active_card = active_shift_card_path(self.shifts_dir, clean_child)
            legacy_card = self.shifts_dir / f"{clean_child}.json"
            card_path = active_card if active_card.is_file() else (legacy_card if legacy_card.is_file() else None)
            if card_path is not None:
                card_data = _read_json_dict(card_path)
                if card_data is not None:
                    card_data["parent_conversation_id"] = clean_new_parent
                    _atomic_write_json(card_path, card_data)
            return child_rec

    def _collect_post_order(self, root_cid: str, *, cascade: bool) -> list[str]:
        order: list[str] = []
        visited: set[str] = set()

        def _dfs(node_cid: str) -> None:
            if node_cid in visited:
                return
            visited.add(node_cid)
            if cascade:
                rec = self._read_active_lease(node_cid)
                if rec is not None:
                    for child_cid in list(rec.children):
                        child_rec = self._read_active_lease(child_cid)
                        # Skip children atomically rebound to a different parent!
                        if child_rec is not None and child_rec.parent_cid != node_cid:
                            continue
                        _dfs(child_cid)
            order.append(node_cid)

        _dfs(root_cid)
        return order

    def release_lease(
        self,
        cid: str,
        *,
        cascade: bool = True,
        retired_fields: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_cid = _sanitize_cid(cid)
        receipt: dict[str, Any] = {
            "root_cid": clean_cid,
            "retired_order": [],
            "archived_cards": [],
            "archived_leases": [],
            "cleaned_worktrees": [],
            "closed_issues": [],
            "errors": [],
        }
        with _ledger_lock(self.ops_dir):
            order = self._collect_post_order(clean_cid, cascade=cascade)
            for target_cid in order:
                rec = self._read_active_lease(target_cid)
                if self._retire_callback is not None:
                    try:
                        self._retire_callback(target_cid)
                    except Exception as exc:
                        receipt["errors"].append({"cid": target_cid, "stage": "retire_callback", "error": str(exc)})
                if rec is not None and rec.worktree_path:
                    try:
                        self._worktree_cleanup_fn(rec.worktree_path)
                        receipt["cleaned_worktrees"].append(rec.worktree_path)
                    except Exception as exc:
                        receipt["errors"].append({"cid": target_cid, "stage": "worktree_cleanup", "error": str(exc)})
                if rec is not None and rec.issue_number is not None:
                    try:
                        self._issue_close_fn(rec.issue_number, target_cid)
                        receipt["closed_issues"].append(rec.issue_number)
                    except Exception as exc:
                        receipt["errors"].append({"cid": target_cid, "stage": "issue_close", "error": str(exc)})
                try:
                    archived_card = transition_shift_card_to_archive(
                        self.shifts_dir,
                        target_cid,
                        retired_fields=retired_fields,
                    )
                    if archived_card is not None:
                        receipt["archived_cards"].append(str(archived_card))
                except Exception as exc:
                    receipt["errors"].append({"cid": target_cid, "stage": "shift_card_archive", "error": str(exc)})

                if rec is not None:
                    rec.status = "archived"
                    rec.released_utc = _utc_now_iso()
                    if rec.parent_cid:
                        parent_rec = self._read_active_lease(rec.parent_cid)
                        if parent_rec is not None and target_cid in parent_rec.children:
                            parent_rec.children = [c for c in parent_rec.children if c != target_cid]
                            self._write_active_lease(parent_rec)
                    archive_path = self._archive_lease_path(target_cid)
                    _atomic_write_json(archive_path, rec.to_dict())
                    _safe_unlink(self._active_lease_path(target_cid))
                    receipt["archived_leases"].append(str(archive_path))

                receipt["retired_order"].append(target_cid)
        return receipt

    def lease_scope(
        self,
        cid: str,
        *,
        parent_cid: str | None = None,
        issue_number: int | None = None,
        worktree_path: str | None = None,
        retired_fields: Mapping[str, Any] | None = None,
    ) -> LeaseScope:
        return LeaseScope(
            self,
            cid,
            parent_cid=parent_cid,
            issue_number=issue_number,
            worktree_path=worktree_path,
            retired_fields=retired_fields,
        )


def atomic_rebind(
    ops_dir: Path | str,
    child_cid: str,
    new_parent_cid: str,
    *,
    shifts_dir: Path | str | None = None,
) -> LeaseRecord:
    """Module-level convenience wrapper for LeaseManager.atomic_rebind."""
    return LeaseManager(ops_dir, shifts_dir=shifts_dir).atomic_rebind(child_cid, new_parent_cid)
