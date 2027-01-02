"""Pre-warmed git worktree and idle conversation shell pool for sub-second agent claims."""

from __future__ import annotations

import collections
import ctypes
import dataclasses
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable
import uuid

from fractalpus.bus.session_pool_reclaimer import SessionPoolReclaimer
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_SAFE_SEGMENT_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _sanitize_segment(raw: str, default: str = "slot") -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("-", raw.strip()).strip("-._")
    return cleaned[:40] if cleaned else default


def _default_shell_factory() -> str:
    return f"shell-{uuid.uuid4().hex[:12]}"


def _free_ram_mb() -> float | None:
    """Return available physical RAM in MiB, or None if unavailable."""
    try:
        import psutil  # type: ignore[import-untyped]

        return float(psutil.virtual_memory().available) / (1024.0 * 1024.0)
    except (ImportError, OSError, AttributeError, ValueError, RuntimeError):
        # Optional psutil unavailable; fall back to OS memory API.
        pass

    if sys.platform == "win32":
        try:

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return float(stat.ullAvailPhys) / (1024.0 * 1024.0)
        except (AttributeError, OSError, ValueError, TypeError):
            # Win32 memory query unavailable; caller skips RAM backpressure check.
            return None
        return None

    try:
        avail_pages = os.sysconf("SC_AVPHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if avail_pages > 0 and page_size > 0:
            return float(avail_pages * page_size) / (1024.0 * 1024.0)
    except (AttributeError, OSError, ValueError):
        pass
    return None


def _cpu_load_ratio() -> float | None:
    """Return current normalized CPU load ratio in [0, +inf), or None if unavailable."""
    cpu_count = max(1, os.cpu_count() or 1)
    try:
        import psutil  # type: ignore[import-untyped]

        if hasattr(psutil, "getloadavg"):
            load_1m = float(psutil.getloadavg()[0])
            return load_1m / float(cpu_count)
        return float(psutil.cpu_percent(interval=None)) / 100.0
    except (ImportError, OSError, AttributeError, ValueError, RuntimeError):
        # Optional psutil unavailable; fall back to os.getloadavg.
        pass

    try:
        load_1m = float(os.getloadavg()[0])
        return load_1m / float(cpu_count)
    except (AttributeError, OSError):
        return None


@dataclasses.dataclass
class WarmSlot:
    """Represents a claimed warm worktree paired with an idle conversation shell."""

    slot_id: str
    worktree_path: str
    conversation_id: str
    worktree_pool_hit: bool
    session_shell_hit: bool
    pool_claim_ms: float
    branch_name: str = ""
    claimed_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "worktree_path": self.worktree_path,
            "conversation_id": self.conversation_id,
            "worktree_pool_hit": self.worktree_pool_hit,
            "session_shell_hit": self.session_shell_hit,
            "pool_claim_ms": self.pool_claim_ms,
            "branch_name": self.branch_name,
            "claimed_at": self.claimed_at,
        }


class SessionPool:
    """Thread-safe pool of pre-warmed detached-HEAD git worktrees and idle shells."""

    def __init__(
        self,
        *,
        repo_root: str | Path,
        pool_root: str | Path | None = None,
        target_warm_size: int = 4,
        shell_factory: Callable[[], str] | None = None,
        shell_releaser: Callable[[str], None] | None = None,
        min_free_ram_mb: float = 512.0,
        max_cpu_load_ratio: float = 0.90,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.pool_root = (
            Path(pool_root).resolve()
            if pool_root is not None
            else self.repo_root / ".ops" / "runtime" / "warm_worktree_pool"
        )
        self.target_warm_size = max(0, int(target_warm_size))
        self._shell_factory: Callable[[], str] = shell_factory or _default_shell_factory
        self._shell_releaser: Callable[[str], None] | None = shell_releaser
        self.min_free_ram_mb = float(min_free_ram_mb)
        self.max_cpu_load_ratio = float(max_cpu_load_ratio)

        self._lock = threading.Lock()
        self._git_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._shutdown = False

        self._warm_worktrees: collections.deque[str] = collections.deque()
        self._idle_shells: collections.deque[str] = collections.deque()
        self._active_worktrees: set[str] = set()
        self._active_shells: set[str] = set()
        self._replenishing = 0
        self._replenish_threads: list[threading.Thread] = []
        self._reclaimer = SessionPoolReclaimer(
            pool_root=self.pool_root,
            min_free_ram_mb=self.min_free_ram_mb,
            max_cpu_load_ratio=self.max_cpu_load_ratio,
            free_ram_probe=_free_ram_mb,
            cpu_load_probe=_cpu_load_ratio,
        )

    def _has_backpressure_headroom(self) -> bool:
        """Return True when system RAM and CPU load allow background pre-warming."""
        _ = os.cpu_count() or 1
        free_ram = _free_ram_mb()
        if free_ram is not None and free_ram < self.min_free_ram_mb:
            return False
        cpu_ratio = _cpu_load_ratio()
        if cpu_ratio is not None and cpu_ratio > self.max_cpu_load_ratio:
            return False
        return True

    def _run_git(self, args: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        target_cwd = cwd if cwd is not None else self.repo_root
        cmd = ["git", "-C", str(target_cwd), *args]
        kwargs = windows_silent_subprocess_kwargs()
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            **kwargs,
        )

    def _create_warm_worktree(self) -> str:
        self.pool_root.mkdir(parents=True, exist_ok=True)
        wt_path = self.pool_root / f"wt-{uuid.uuid4().hex[:12]}"
        with self._git_lock:
            result = self._run_git(["worktree", "add", "--detach", str(wt_path), "HEAD"])
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(f"git worktree add failed for {wt_path}: {detail}")
        return str(wt_path)

    def _remove_worktree(self, worktree_path: str) -> bool:
        if not worktree_path:
            return True
        with self._git_lock:
            result = self._run_git(["worktree", "remove", "--force", worktree_path])
        if result.returncode == 0:
            return True
        if not Path(worktree_path).exists():
            with self._git_lock:
                self._run_git(["worktree", "prune"])
            return True
        return False

    def _warm_sync(
        self,
        desired: int,
        *,
        respect_backpressure: bool,
    ) -> dict[str, Any]:
        warmed_wt = 0
        warmed_sh = 0
        skipped_bp = 0
        errors: list[str] = []

        while not self._stop_event.is_set():
            with self._lock:
                if self._shutdown:
                    break
                need_wt = len(self._warm_worktrees) < desired
                need_sh = len(self._idle_shells) < desired
                if not need_wt and not need_sh:
                    break

            if respect_backpressure and not self._has_backpressure_headroom():
                skipped_bp += 1
                self.reclaim_idle()
                break

            if need_wt:
                wt_path = ""
                try:
                    wt_path = self._create_warm_worktree()
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"DEGRADED:worktree:{type(exc).__name__}: {exc}")
                    need_wt = False
                else:
                    discard = False
                    with self._lock:
                        if self._shutdown or self._stop_event.is_set():
                            discard = True
                        else:
                            self._warm_worktrees.append(wt_path)
                            self._reclaimer.record_heartbeat("worktree", wt_path)
                            warmed_wt += 1
                    if discard:
                        self._remove_worktree(wt_path)
                        break

            if need_sh:
                try:
                    shell_id = self._shell_factory()
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"DEGRADED:shell:{type(exc).__name__}: {exc}")
                    need_sh = False
                else:
                    discard_shell = False
                    with self._lock:
                        if self._shutdown or self._stop_event.is_set():
                            discard_shell = True
                        else:
                            self._idle_shells.append(shell_id)
                            self._reclaimer.record_heartbeat("shell", shell_id)
                            warmed_sh += 1
                    if discard_shell:
                        if self._shell_releaser is not None:
                            try:
                                self._shell_releaser(shell_id)
                            except Exception as exc:  # noqa: BLE001
                                errors.append(f"DEGRADED:shell_release:{type(exc).__name__}: {exc}")
                        break

            if not need_wt and not need_sh:
                break

        with self._lock:
            return {
                "warmed_worktrees": warmed_wt,
                "warmed_shells": warmed_sh,
                "warm_worktrees": len(self._warm_worktrees),
                "idle_shells": len(self._idle_shells),
                "skipped_backpressure": skipped_bp,
                "target_warm_size": self.target_warm_size,
                "pool_root": str(self.pool_root),
                "errors": errors,
            }

    def _prune_dead_threads_locked(self) -> None:
        self._replenish_threads = [t for t in self._replenish_threads if t.is_alive()]

    def _trigger_replenish(self, desired: int | None = None) -> bool:
        target = self.target_warm_size if desired is None else max(0, int(desired))
        if target <= 0:
            return False

        with self._lock:
            if self._shutdown or self._stop_event.is_set():
                return False
            self._prune_dead_threads_locked()
            if len(self._warm_worktrees) >= target and len(self._idle_shells) >= target:
                return False
            self._replenishing += 1

        def _worker() -> None:
            try:
                self._warm_sync(target, respect_backpressure=True)
            finally:
                with self._lock:
                    self._replenishing = max(0, self._replenishing - 1)
                    self._prune_dead_threads_locked()

        thread = threading.Thread(
            target=_worker,
            name="fractalpus-session-pool-replenish",
            daemon=True,
        )
        with self._lock:
            if self._shutdown or self._stop_event.is_set():
                self._replenishing = max(0, self._replenishing - 1)
                return False
            self._replenish_threads.append(thread)
        thread.start()
        return True

    def warm(self, count: int | None = None, *, wait: bool = True) -> dict[str, Any]:
        """Pre-warm detached-HEAD git worktrees and idle conversation shells."""
        desired = self.target_warm_size if count is None else max(0, int(count))
        if wait:
            return self._warm_sync(desired, respect_backpressure=False)

        scheduled = self._trigger_replenish(desired)
        with self._lock:
            return {
                "warmed_worktrees": 0,
                "warmed_shells": 0,
                "warm_worktrees": len(self._warm_worktrees),
                "idle_shells": len(self._idle_shells),
                "scheduled": scheduled,
                "replenishing": self._replenishing,
                "target_warm_size": self.target_warm_size,
                "pool_root": str(self.pool_root),
                "errors": [],
            }

    def claim_warm_slot(self, slot_name: str = "", *, branch_name: str | None = None) -> WarmSlot:
        """Atomically claim a warm worktree and idle shell, then replenish asynchronously."""
        t0 = time.perf_counter()
        claimed_at = time.time()

        worktree_path = ""
        conversation_id = ""
        worktree_pool_hit = False
        session_shell_hit = False

        stale_worktrees: list[str] = []
        with self._lock:
            if self._shutdown:
                raise RuntimeError("SessionPool is shut down")
            while self._warm_worktrees:
                candidate = self._warm_worktrees.popleft()
                candidate_path = Path(candidate)
                if candidate_path.is_dir() and (candidate_path / ".git").exists():
                    worktree_path = candidate
                    worktree_pool_hit = True
                    self._active_worktrees.add(worktree_path)
                    self._reclaimer.forget("worktree", worktree_path)
                    break
                stale_worktrees.append(candidate)
            if self._idle_shells:
                conversation_id = self._idle_shells.popleft()
                session_shell_hit = True
                self._active_shells.add(conversation_id)
                self._reclaimer.forget("shell", conversation_id)

        for stale_wt in stale_worktrees:
            self._remove_worktree(stale_wt)

        try:
            if not worktree_pool_hit:
                worktree_path = self._create_warm_worktree()
                with self._lock:
                    self._active_worktrees.add(worktree_path)

            if not session_shell_hit:
                conversation_id = self._shell_factory()
                with self._lock:
                    self._active_shells.add(conversation_id)
        except Exception:
            self.release_slot(worktree_path=worktree_path, conversation_id=conversation_id)
            raise

        branch = (branch_name or "").strip()
        if branch:
            with self._git_lock:
                result = self._run_git(["checkout", "-B", branch], cwd=Path(worktree_path))
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                self.release_slot(worktree_path=worktree_path, conversation_id=conversation_id)
                raise RuntimeError(f"git checkout -B {branch} failed in {worktree_path}: {detail}")

        slot_id = _sanitize_segment(slot_name, default="") if slot_name.strip() else ""
        if not slot_id:
            slot_id = f"slot-{uuid.uuid4().hex[:10]}"

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self._trigger_replenish()

        return WarmSlot(
            slot_id=slot_id,
            worktree_path=worktree_path,
            conversation_id=conversation_id,
            worktree_pool_hit=worktree_pool_hit,
            session_shell_hit=session_shell_hit,
            pool_claim_ms=elapsed_ms,
            branch_name=branch,
            claimed_at=claimed_at,
        )

    def release_slot(self, *, worktree_path: str = "", conversation_id: str = "") -> bool:
        """Remove a claimed worktree via git and release its conversation shell."""
        ok = True
        if worktree_path:
            with self._lock:
                self._active_worktrees.discard(worktree_path)
            if not self._remove_worktree(worktree_path):
                ok = False

        if conversation_id:
            with self._lock:
                self._active_shells.discard(conversation_id)
            if self._shell_releaser is not None:
                try:
                    self._shell_releaser(conversation_id)
                except Exception as exc:  # noqa: BLE001
                    self._last_release_error = f"DEGRADED:shell_release:{type(exc).__name__}: {exc}"
                    ok = False

        return ok

    def reclaim_idle(
        self,
        *,
        now: float | None = None,
        free_ram_mb: float | None = None,
        cpu_load_ratio: float | None = None,
        heartbeat_ttl_s: float | None = None,
    ) -> dict[str, Any]:
        """Reclaim zombie, expired, or pressure-evicted warm entries."""
        with self._lock:
            warm_snapshot = list(self._warm_worktrees)
            shell_snapshot = list(self._idle_shells)

        def _release_shell(shell_id: str) -> bool:
            if self._shell_releaser is None:
                return True
            self._shell_releaser(shell_id)
            return True

        receipt = self._reclaimer.reclaim(
            warm_worktrees=warm_snapshot,
            idle_shells=shell_snapshot,
            remove_worktree=self._remove_worktree,
            release_shell=_release_shell,
            now=now,
            free_ram_mb=free_ram_mb,
            cpu_load_ratio=cpu_load_ratio,
            heartbeat_ttl_s=heartbeat_ttl_s,
        )

        reclaimed_wt = set(receipt.reclaimed_worktrees)
        reclaimed_sh = set(receipt.reclaimed_shells)
        if reclaimed_wt or reclaimed_sh:
            with self._lock:
                if reclaimed_wt:
                    self._warm_worktrees = collections.deque(
                        wt for wt in self._warm_worktrees if wt not in reclaimed_wt
                    )
                if reclaimed_sh:
                    self._idle_shells = collections.deque(
                        sh for sh in self._idle_shells if sh not in reclaimed_sh
                    )
        return receipt.to_dict()

    def status(self) -> dict[str, Any]:
        """Return current pool depth and activity counters."""
        with self._lock:
            return {
                "warm_worktrees": len(self._warm_worktrees),
                "idle_shells": len(self._idle_shells),
                "active_claims": max(len(self._active_worktrees), len(self._active_shells)),
                "replenishing": self._replenishing,
                "target_warm_size": self.target_warm_size,
                "pool_root": str(self.pool_root),
                "reclaimer_receipt_path": str(self._reclaimer.receipt_path),
            }

    def shutdown(self) -> None:
        """Stop replenishment, remove unused pre-warmed worktrees, and prune git metadata."""
        with self._lock:
            self._shutdown = True
            self._stop_event.set()
            threads = list(self._replenish_threads)

        for thread in threads:
            if thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=10.0)

        with self._lock:
            unused_worktrees = list(self._warm_worktrees)
            self._warm_worktrees.clear()
            unused_shells = list(self._idle_shells)
            self._idle_shells.clear()
            self._prune_dead_threads_locked()

        for wt_path in unused_worktrees:
            self._remove_worktree(wt_path)

        if self._shell_releaser is not None:
            for shell_id in unused_shells:
                try:
                    self._shell_releaser(shell_id)
                except Exception as exc:  # noqa: BLE001
                    self._last_release_error = f"DEGRADED:shell_release:{type(exc).__name__}: {exc}"

        with self._git_lock:
            self._run_git(["worktree", "prune"])


__all__ = ["SessionPool", "WarmSlot"]
