"""Unbounded session-pool health & idle-reclamation broker.

Reclaims idle or zombie pooled worktrees and shells strictly from live OS
pressure (RAM/CPU headroom) and heartbeat expiry, persisting crash-safe
reclamation receipts via ``fractalpus.fs_atomic``.
"""

from __future__ import annotations

import dataclasses
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclasses.dataclass
class ReclamationReceipt:
    """Crash-safe receipt emitted after a reclamation pass."""

    timestamp_utc: str
    trigger_reasons: list[str]
    free_ram_mb: float | None
    cpu_load_ratio: float | None
    min_free_ram_mb: float
    max_cpu_load_ratio: float
    heartbeat_ttl_s: float
    reclaimed_worktrees: list[str]
    reclaimed_shells: list[str]
    zombie_worktrees: list[str]
    errors: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "trigger_reasons": list(self.trigger_reasons),
            "free_ram_mb": self.free_ram_mb,
            "cpu_load_ratio": self.cpu_load_ratio,
            "min_free_ram_mb": self.min_free_ram_mb,
            "max_cpu_load_ratio": self.max_cpu_load_ratio,
            "heartbeat_ttl_s": self.heartbeat_ttl_s,
            "reclaimed_worktrees": list(self.reclaimed_worktrees),
            "reclaimed_shells": list(self.reclaimed_shells),
            "zombie_worktrees": list(self.zombie_worktrees),
            "errors": list(self.errors),
        }


class SessionPoolReclaimer:
    """Tracks pool item heartbeats and reclaims idle/zombie entries under pressure."""

    def __init__(
        self,
        *,
        pool_root: str | Path,
        receipt_path: str | Path | None = None,
        min_free_ram_mb: float = 512.0,
        max_cpu_load_ratio: float = 0.90,
        heartbeat_ttl_s: float = 900.0,
        free_ram_probe: Callable[[], float | None] | None = None,
        cpu_load_probe: Callable[[], float | None] | None = None,
    ) -> None:
        self.pool_root = Path(pool_root)
        self.receipt_path = (
            Path(receipt_path)
            if receipt_path is not None
            else self.pool_root / "reclamation_receipt.json"
        )
        self.min_free_ram_mb = float(min_free_ram_mb)
        self.max_cpu_load_ratio = float(max_cpu_load_ratio)
        self.heartbeat_ttl_s = max(0.0, float(heartbeat_ttl_s))
        self._free_ram_probe = free_ram_probe
        self._cpu_load_probe = cpu_load_probe
        self._lock = threading.Lock()
        self._heartbeats: dict[tuple[str, str], float] = {}
        self._last_receipt: ReclamationReceipt | None = None

    def record_heartbeat(self, kind: str, item_id: str, *, now: float | None = None) -> None:
        """Record the latest liveness timestamp for a pooled worktree or shell."""
        if not item_id:
            return
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._heartbeats[(kind, item_id)] = ts

    def forget(self, kind: str, item_id: str) -> None:
        """Remove heartbeat tracking for a claimed or removed item."""
        if not item_id:
            return
        with self._lock:
            self._heartbeats.pop((kind, item_id), None)

    def last_seen(self, kind: str, item_id: str) -> float | None:
        with self._lock:
            return self._heartbeats.get((kind, item_id))

    @property
    def last_receipt(self) -> ReclamationReceipt | None:
        with self._lock:
            return self._last_receipt

    def assess_pressure(
        self,
        *,
        free_ram_mb: float | None = None,
        cpu_load_ratio: float | None = None,
    ) -> tuple[bool, list[str], float | None, float | None]:
        """Evaluate live OS pressure from RAM and CPU headroom."""
        ram = (
            free_ram_mb
            if free_ram_mb is not None
            else (self._free_ram_probe() if self._free_ram_probe is not None else None)
        )
        cpu = (
            cpu_load_ratio
            if cpu_load_ratio is not None
            else (self._cpu_load_probe() if self._cpu_load_probe is not None else None)
        )
        reasons: list[str] = []
        if ram is not None and ram < self.min_free_ram_mb:
            reasons.append("low_ram")
        if cpu is not None and cpu > self.max_cpu_load_ratio:
            reasons.append("high_cpu")
        return bool(reasons), reasons, ram, cpu

    @staticmethod
    def _is_zombie_worktree(worktree_path: str) -> bool:
        path = Path(worktree_path)
        return not path.is_dir() or not (path / ".git").exists()

    def reclaim(
        self,
        *,
        warm_worktrees: Sequence[str],
        idle_shells: Sequence[str],
        remove_worktree: Callable[[str], bool],
        release_shell: Callable[[str], bool] | None = None,
        now: float | None = None,
        free_ram_mb: float | None = None,
        cpu_load_ratio: float | None = None,
        heartbeat_ttl_s: float | None = None,
        persist_receipt: bool = True,
    ) -> ReclamationReceipt:
        """Reclaim zombie, heartbeat-expired, or pressure-evicted pooled entries."""
        ts = time.monotonic() if now is None else float(now)
        ttl = self.heartbeat_ttl_s if heartbeat_ttl_s is None else max(0.0, float(heartbeat_ttl_s))
        under_pressure, pressure_reasons, ram, cpu = self.assess_pressure(
            free_ram_mb=free_ram_mb,
            cpu_load_ratio=cpu_load_ratio,
        )

        trigger_reasons: list[str] = list(pressure_reasons)
        reclaimed_worktrees: list[str] = []
        reclaimed_shells: list[str] = []
        zombie_worktrees: list[str] = []
        errors: list[str] = []

        with self._lock:
            wt_seen = {wt: self._heartbeats.get(("worktree", wt), ts) for wt in warm_worktrees}
            sh_seen = {sh: self._heartbeats.get(("shell", sh), ts) for sh in idle_shells}

        ordered_wt = sorted(warm_worktrees, key=lambda wt: wt_seen.get(wt, ts))
        ordered_sh = sorted(idle_shells, key=lambda sh: sh_seen.get(sh, ts))

        has_expired = False
        has_zombie = False

        for wt in ordered_wt:
            seen_at = wt_seen.get(wt, ts)
            zombie = self._is_zombie_worktree(wt)
            expired = (ts - seen_at) > ttl
            if not (zombie or expired or under_pressure):
                continue
            if zombie:
                has_zombie = True
            if expired:
                has_expired = True
            try:
                removed = bool(remove_worktree(wt))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"worktree:{wt}:{exc}")
                continue
            if removed:
                reclaimed_worktrees.append(wt)
                if zombie:
                    zombie_worktrees.append(wt)
                self.forget("worktree", wt)
            else:
                errors.append(f"worktree:{wt}:remove_failed")

        for sh in ordered_sh:
            seen_at = sh_seen.get(sh, ts)
            expired = (ts - seen_at) > ttl
            if not (expired or under_pressure):
                continue
            if expired:
                has_expired = True
            if release_shell is None:
                reclaimed_shells.append(sh)
                self.forget("shell", sh)
                continue
            try:
                released = bool(release_shell(sh))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"shell:{sh}:{exc}")
                continue
            if released:
                reclaimed_shells.append(sh)
                self.forget("shell", sh)
            else:
                errors.append(f"shell:{sh}:release_failed")

        if has_zombie and "zombie_worktree" not in trigger_reasons:
            trigger_reasons.append("zombie_worktree")
        if has_expired and "heartbeat_expired" not in trigger_reasons:
            trigger_reasons.append("heartbeat_expired")

        receipt = ReclamationReceipt(
            timestamp_utc=_utc_now_iso(),
            trigger_reasons=trigger_reasons,
            free_ram_mb=ram,
            cpu_load_ratio=cpu,
            min_free_ram_mb=self.min_free_ram_mb,
            max_cpu_load_ratio=self.max_cpu_load_ratio,
            heartbeat_ttl_s=ttl,
            reclaimed_worktrees=reclaimed_worktrees,
            reclaimed_shells=reclaimed_shells,
            zombie_worktrees=zombie_worktrees,
            errors=errors,
        )

        with self._lock:
            self._last_receipt = receipt

        if persist_receipt and (reclaimed_worktrees or reclaimed_shells or errors or trigger_reasons):
            atomic_write_json(self.receipt_path, receipt.to_dict())

        return receipt


__all__ = ["ReclamationReceipt", "SessionPoolReclaimer"]
