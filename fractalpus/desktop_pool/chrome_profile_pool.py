"""Isolated Parallel Chrome Profile & Tab-Group Lease Pool.

Provides disjoint, crash-safe Chrome profile and tab-group leases for parallel
browser automation under strict Canon Law 1 invariants:

- **100% pure Python stdlib** runtime (no third-party packages).
- **Zero invented static concurrency caps**: admission is governed strictly by
  live OS RAM/CPU/GPU headroom and HTTP 429 / Retry-After backpressure via
  ``CrossProjectHeadroomBroker``.
- **Clean lockfile & temp profile lifecycle**: removes Chrome singleton lock
  artifacts (``SingletonLock``, ``SingletonCookie``, ``SingletonSocket``,
  ``lockfile``) and temporary profile directories on release, reap, or teardown.
- **Crash-safe Tier B pause/resume flags**: atomic JSON writes with flush,
  ``os.fsync``, and ``os.replace`` so leases can pause on payments, MFA,
  CAPTCHA, or login walls and recover cleanly across restarts.
- **Canon Law 1 hardware-input-only policy**: explicitly rejects headless CDP,
  ``Runtime.evaluate``, ``curl``, and other bypass drivers in favor of genuine
  OS hardware mouse/keyboard input.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.runtime.headroom_broker import (
    CrossProjectHeadroomBroker,
    HeadroomBrokerDecision,
)

HARDWARE_INPUT_POLICY = "os_hardware_input_only"

ALLOWED_HARDWARE_INPUT_DRIVERS = frozenset(
    {
        "os_hardware_input_only",
        "os_hardware",
        "hardware_input",
        "sendinput",
        "ghost_hands_hardware",
    }
)

FORBIDDEN_AUTOMATION_DRIVERS = frozenset(
    {
        "cdp",
        "runtime.evaluate",
        "devtools",
        "headless",
        "puppeteer",
        "playwright",
        "selenium",
        "curl",
        "urllib",
        "requests",
        "httpx",
        "wm_settext",
        "osc_bypass",
        "rpc_bypass",
    }
)

CHROME_LOCK_FILES = (
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
    "lockfile",
)

TIER_B_PAUSE_FILENAME = ".tier_b_pause.json"

ALLOWED_TIER_B_CATEGORIES = frozenset(
    {
        "payment",
        "mfa",
        "captcha",
        "login",
        "destructive",
        "external_post",
        "manual",
    }
)

_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _normalize_slash_path(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    return text.rstrip("/")


def _sanitize_slug(raw: str) -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", raw.strip()).strip("-._")
    return cleaned[:48] or "agent"


def _is_forbidden_chrome_profile(raw_path: str) -> bool:
    """Return True if ``raw_path`` targets a user default Chrome profile or traversal."""
    norm = _normalize_slash_path(raw_path)
    if not norm:
        return True
    parts = [segment.lower() for segment in norm.split("/") if segment]
    if not parts or ".." in parts:
        return True
    if parts == ["default"]:
        return True
    joined = "/".join(parts)
    if "user data/default" in joined:
        return True
    return joined.endswith(
        (
            "google/chrome/user data",
            "chrome/user data",
            "chromium/user data",
            "chromium/default",
            "google/chrome/default",
            "chrome/default",
        )
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Crash-safe atomic JSON write using temp file + flush + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def validate_input_driver_policy(driver: str) -> tuple[bool, str]:
    """Enforce Canon Law 1: accept only genuine OS hardware input drivers.

    Returns ``(allowed, reason)``.
    """
    if not isinstance(driver, str) or not driver.strip():
        return False, "invalid_input_driver"
    normalized = driver.strip().lower()
    if normalized in ALLOWED_HARDWARE_INPUT_DRIVERS:
        return True, "hardware_input_allowed"
    for forbidden in FORBIDDEN_AUTOMATION_DRIVERS:
        if forbidden in normalized:
            return False, f"canon_law_1_forbidden_driver:{forbidden}"
    return False, f"canon_law_1_unrecognized_driver:{normalized}"


def clean_chrome_lockfiles(profile_dir: Path | str) -> list[str]:
    """Remove Chrome singleton lockfiles inside ``profile_dir`` safely.

    Never follows symlinks outside ``profile_dir``. Returns the names of
    removed lock artifacts.
    """
    root = Path(profile_dir)
    if not root.exists() or not root.is_dir():
        return []
    removed: list[str] = []
    for name in CHROME_LOCK_FILES:
        candidate = root / name
        try:
            if candidate.is_symlink() or candidate.is_file():
                candidate.unlink()
                removed.append(name)
        except OSError:
            continue
    return removed


def _is_within_root(target: Path, root: Path) -> bool:
    try:
        resolved_target = target.resolve()
        resolved_root = root.resolve()
    except OSError:
        return False
    return resolved_target != resolved_root and resolved_root in resolved_target.parents


@dataclass(frozen=True)
class TierBPauseState:
    """Crash-safe persisted Tier B pause flag for one Chrome profile lease."""

    lease_id: str
    reason: str
    category: str
    paused_at: float
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "lease_id": self.lease_id,
            "status": "paused_tier_b",
            "reason": self.reason,
            "category": self.category,
            "paused_at": self.paused_at,
            "details": dict(self.details),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TierBPauseState:
        return cls(
            lease_id=str(data.get("lease_id", "")),
            reason=str(data.get("reason", "")),
            category=str(data.get("category", "manual")),
            paused_at=float(data.get("paused_at", 0.0)),
            details=dict(data.get("details") or {}),
        )


@dataclass(frozen=True)
class TabGroupLease:
    """Immutable lease record for one Chrome tab group within a profile."""

    group_id: str
    label: str
    color: str
    tab_ids: tuple[str, ...]
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "label": self.label,
            "color": self.color,
            "tab_ids": list(self.tab_ids),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ChromeProfileLease:
    """Immutable lease record for one isolated Chrome profile."""

    lease_id: str
    agent_id: str
    profile_dir: str
    status: str
    input_policy: str
    acquired_at: float
    updated_at: float
    headroom_lease_id: str | None = None
    owner_pid: int | None = None
    expires_at: float | None = None
    cleanup_temp_dir: bool = True
    tier_b_pause: TierBPauseState | None = None
    tab_groups: tuple[TabGroupLease, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "agent_id": self.agent_id,
            "profile_dir": self.profile_dir,
            "status": self.status,
            "input_policy": self.input_policy,
            "acquired_at": self.acquired_at,
            "updated_at": self.updated_at,
            "headroom_lease_id": self.headroom_lease_id,
            "owner_pid": self.owner_pid,
            "expires_at": self.expires_at,
            "cleanup_temp_dir": self.cleanup_temp_dir,
            "tier_b_pause": (
                self.tier_b_pause.to_dict() if self.tier_b_pause is not None else None
            ),
            "tab_groups": [group.to_dict() for group in self.tab_groups],
        }


@dataclass(frozen=True)
class ChromeProfileAcquireResult:
    """Structured result of a Chrome profile lease acquisition attempt."""

    ok: bool
    admitted: bool
    action: str
    reason: str
    retry_after_seconds: float
    lease: ChromeProfileLease | None = None
    headroom_decision: HeadroomBrokerDecision | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "admitted": self.admitted,
            "action": self.action,
            "reason": self.reason,
            "retry_after_seconds": self.retry_after_seconds,
            "lease": self.lease.to_dict() if self.lease is not None else None,
            "headroom_action": (
                self.headroom_decision.action
                if self.headroom_decision is not None
                else None
            ),
        }


class ChromeProfilePool:
    """Isolated parallel Chrome profile & tab-group lease manager.

    Concurrency scales strictly with live OS headroom and HTTP 429 Retry-After
    backpressure via ``CrossProjectHeadroomBroker`` (zero static integer caps).
    """

    def __init__(
        self,
        *,
        profile_root: Path | str | None = None,
        headroom_broker: CrossProjectHeadroomBroker | None = None,
        workspace: str = "chrome_profile_pool",
        clock: Callable[[], float] = time.time,
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> None:
        default_root = Path(tempfile.gettempdir()) / "fractalpus_chrome_profile_pool"
        self.profile_root = Path(profile_root) if profile_root is not None else default_root
        self.workspace = str(workspace or "chrome_profile_pool")
        self._headroom_broker = (
            headroom_broker
            if headroom_broker is not None
            else CrossProjectHeadroomBroker(clock=clock)
        )
        self._clock = clock
        self._pid_alive_fn = pid_alive_fn
        self._lock = threading.RLock()
        self._leases: dict[str, ChromeProfileLease] = {}

    def _pause_flag_path(self, profile_dir: Path | str) -> Path:
        return Path(profile_dir) / TIER_B_PAUSE_FILENAME

    def _now(self) -> float:
        now = float(self._clock())
        if not math.isfinite(now):
            raise ValueError("clock returned non-finite timestamp")
        return now

    def acquire_profile(
        self,
        agent_id: str,
        *,
        input_driver: str = HARDWARE_INPUT_POLICY,
        requested_profile_dir: Path | str | None = None,
        provider: str | None = None,
        wait_age_seconds: float = 0.0,
        owner_pid: int | None = None,
        lease_ttl_seconds: float | None = None,
        cleanup_temp_dir: bool = True,
    ) -> ChromeProfileAcquireResult:
        """Acquire an isolated Chrome profile lease governed by live headroom."""
        if not isinstance(agent_id, str) or not agent_id.strip():
            return ChromeProfileAcquireResult(
                ok=False,
                admitted=False,
                action="reject",
                reason="invalid_agent_id",
                retry_after_seconds=0.0,
            )

        driver_ok, driver_reason = validate_input_driver_policy(input_driver)
        if not driver_ok:
            return ChromeProfileAcquireResult(
                ok=False,
                admitted=False,
                action="reject",
                reason=driver_reason,
                retry_after_seconds=0.0,
            )

        if requested_profile_dir is not None and _is_forbidden_chrome_profile(
            str(requested_profile_dir)
        ):
            return ChromeProfileAcquireResult(
                ok=False,
                admitted=False,
                action="reject",
                reason="default_chrome_profile_forbidden",
                retry_after_seconds=0.0,
            )

        if owner_pid is not None and (
            isinstance(owner_pid, bool) or not isinstance(owner_pid, int) or owner_pid <= 0
        ):
            return ChromeProfileAcquireResult(
                ok=False,
                admitted=False,
                action="reject",
                reason="invalid_owner_pid",
                retry_after_seconds=0.0,
            )

        if lease_ttl_seconds is not None and (
            isinstance(lease_ttl_seconds, bool)
            or not isinstance(lease_ttl_seconds, (int, float))
            or not math.isfinite(float(lease_ttl_seconds))
            or float(lease_ttl_seconds) <= 0.0
        ):
            return ChromeProfileAcquireResult(
                ok=False,
                admitted=False,
                action="reject",
                reason="invalid_lease_ttl",
                retry_after_seconds=0.0,
            )

        decision = self._headroom_broker.request_admission(
            workspace=self.workspace,
            provider=provider,
            wait_age_seconds=max(0.0, float(wait_age_seconds)),
            acquire_lease=True,
        )
        if not decision.admitted:
            retry_after = float(decision.retry_after_seconds or 0.0)
            if not math.isfinite(retry_after) or retry_after < 0.0:
                retry_after = 0.0
            return ChromeProfileAcquireResult(
                ok=True,
                admitted=False,
                action=decision.action,
                reason=decision.reason,
                retry_after_seconds=retry_after,
                headroom_decision=decision,
            )

        clean_agent = agent_id.strip()
        with self._lock:
            lease_id = f"cprof-{uuid.uuid4().hex[:12]}"
            if requested_profile_dir is not None:
                profile_path = Path(requested_profile_dir)
                resolved_str = _normalize_slash_path(str(profile_path))
                for existing in self._leases.values():
                    if existing.profile_dir.lower() == resolved_str.lower():
                        if decision.lease_id is not None:
                            self._headroom_broker.release_lease(decision.lease_id)
                        return ChromeProfileAcquireResult(
                            ok=False,
                            admitted=False,
                            action="reject",
                            reason="profile_dir_conflict",
                            retry_after_seconds=0.0,
                            headroom_decision=decision,
                        )
            else:
                slug = _sanitize_slug(clean_agent)
                profile_path = self.profile_root / f"profile-{slug}-{lease_id[-8:]}"
                resolved_str = _normalize_slash_path(str(profile_path))

            profile_path.mkdir(parents=True, exist_ok=True)
            now = self._now()
            expires_at = (
                now + float(lease_ttl_seconds) if lease_ttl_seconds is not None else None
            )
            pause_state = self._read_pause_flag(profile_path)
            status = "paused_tier_b" if pause_state is not None else "active"

            lease = ChromeProfileLease(
                lease_id=lease_id,
                agent_id=clean_agent,
                profile_dir=resolved_str,
                status=status,
                input_policy=HARDWARE_INPUT_POLICY,
                acquired_at=now,
                updated_at=now,
                headroom_lease_id=decision.lease_id,
                owner_pid=owner_pid,
                expires_at=expires_at,
                cleanup_temp_dir=bool(cleanup_temp_dir),
                tier_b_pause=pause_state,
            )
            self._leases[lease_id] = lease
            return ChromeProfileAcquireResult(
                ok=True,
                admitted=True,
                action="admit",
                reason=decision.reason,
                retry_after_seconds=0.0,
                lease=lease,
                headroom_decision=decision,
            )

    def _read_pause_flag(self, profile_dir: Path | str) -> TierBPauseState | None:
        flag_path = self._pause_flag_path(profile_dir)
        if not flag_path.is_file():
            return None
        try:
            raw = json.loads(flag_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict) or raw.get("status") != "paused_tier_b":
            return None
        return TierBPauseState.from_dict(raw)

    def load_tier_b_pause_state(self, profile_dir_or_lease_id: str | Path) -> TierBPauseState | None:
        """Read persisted crash-safe Tier B pause state by lease ID or profile path."""
        with self._lock:
            lease = self._leases.get(str(profile_dir_or_lease_id))
            profile_dir = Path(lease.profile_dir) if lease is not None else Path(profile_dir_or_lease_id)
        return self._read_pause_flag(profile_dir)

    def pause_for_tier_b(
        self,
        lease_id: str,
        *,
        reason: str,
        category: str = "manual",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically persist a Tier B pause flag and mark the lease paused."""
        clean_category = category.strip().lower() if isinstance(category, str) else "manual"
        if clean_category not in ALLOWED_TIER_B_CATEGORIES:
            return {"ok": False, "error": f"invalid_tier_b_category:{clean_category}"}
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                return {"ok": False, "error": "lease_not_found"}
            now = self._now()
            pause_state = TierBPauseState(
                lease_id=lease.lease_id,
                reason=str(reason or "tier_b_pause"),
                category=clean_category,
                paused_at=now,
                details=dict(details or {}),
            )
            flag_path = self._pause_flag_path(lease.profile_dir)
            _atomic_write_json(flag_path, pause_state.to_dict())
            updated = ChromeProfileLease(
                lease_id=lease.lease_id,
                agent_id=lease.agent_id,
                profile_dir=lease.profile_dir,
                status="paused_tier_b",
                input_policy=lease.input_policy,
                acquired_at=lease.acquired_at,
                updated_at=now,
                headroom_lease_id=lease.headroom_lease_id,
                owner_pid=lease.owner_pid,
                expires_at=lease.expires_at,
                cleanup_temp_dir=lease.cleanup_temp_dir,
                tier_b_pause=pause_state,
                tab_groups=lease.tab_groups,
            )
            self._leases[lease.lease_id] = updated
            return {
                "ok": True,
                "lease_id": lease.lease_id,
                "status": "paused_tier_b",
                "pause_flag_path": _normalize_slash_path(str(flag_path)),
                "pause_state": pause_state.to_dict(),
            }

    def resume_from_tier_b(self, lease_id: str) -> dict[str, Any]:
        """Clear the persisted Tier B pause flag and resume the lease."""
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                return {"ok": False, "error": "lease_not_found"}
            flag_path = self._pause_flag_path(lease.profile_dir)
            removed = False
            try:
                if flag_path.is_file():
                    flag_path.unlink()
                    removed = True
            except OSError:
                pass
            now = self._now()
            updated = ChromeProfileLease(
                lease_id=lease.lease_id,
                agent_id=lease.agent_id,
                profile_dir=lease.profile_dir,
                status="active",
                input_policy=lease.input_policy,
                acquired_at=lease.acquired_at,
                updated_at=now,
                headroom_lease_id=lease.headroom_lease_id,
                owner_pid=lease.owner_pid,
                expires_at=lease.expires_at,
                cleanup_temp_dir=lease.cleanup_temp_dir,
                tier_b_pause=None,
                tab_groups=lease.tab_groups,
            )
            self._leases[lease.lease_id] = updated
            return {
                "ok": True,
                "lease_id": lease.lease_id,
                "status": "active",
                "pause_flag_removed": removed,
            }

    def acquire_tab_group(
        self,
        lease_id: str,
        *,
        label: str,
        color: str = "blue",
        tab_ids: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Attach a new disjoint tab-group lease inside an active profile lease."""
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                return {"ok": False, "error": "lease_not_found"}
            now = self._now()
            group = TabGroupLease(
                group_id=f"tgrp-{uuid.uuid4().hex[:10]}",
                label=str(label or "group"),
                color=str(color or "blue"),
                tab_ids=tuple(str(t) for t in tab_ids),
                created_at=now,
            )
            updated = ChromeProfileLease(
                lease_id=lease.lease_id,
                agent_id=lease.agent_id,
                profile_dir=lease.profile_dir,
                status=lease.status,
                input_policy=lease.input_policy,
                acquired_at=lease.acquired_at,
                updated_at=now,
                headroom_lease_id=lease.headroom_lease_id,
                owner_pid=lease.owner_pid,
                expires_at=lease.expires_at,
                cleanup_temp_dir=lease.cleanup_temp_dir,
                tier_b_pause=lease.tier_b_pause,
                tab_groups=(*lease.tab_groups, group),
            )
            self._leases[lease.lease_id] = updated
            return {"ok": True, "lease_id": lease.lease_id, "tab_group": group.to_dict()}

    def release_tab_group(self, lease_id: str, group_id: str) -> dict[str, Any]:
        """Remove a tab-group lease from a profile lease."""
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                return {"ok": False, "error": "lease_not_found"}
            remaining = tuple(g for g in lease.tab_groups if g.group_id != group_id)
            if len(remaining) == len(lease.tab_groups):
                return {"ok": False, "error": "tab_group_not_found"}
            now = self._now()
            updated = ChromeProfileLease(
                lease_id=lease.lease_id,
                agent_id=lease.agent_id,
                profile_dir=lease.profile_dir,
                status=lease.status,
                input_policy=lease.input_policy,
                acquired_at=lease.acquired_at,
                updated_at=now,
                headroom_lease_id=lease.headroom_lease_id,
                owner_pid=lease.owner_pid,
                expires_at=lease.expires_at,
                cleanup_temp_dir=lease.cleanup_temp_dir,
                tier_b_pause=lease.tier_b_pause,
                tab_groups=remaining,
            )
            self._leases[lease.lease_id] = updated
            return {
                "ok": True,
                "lease_id": lease.lease_id,
                "released_group_id": group_id,
                "remaining_tab_groups": len(remaining),
            }

    def release_profile(self, lease_id: str, *, force_cleanup: bool = False) -> dict[str, Any]:
        """Release a profile lease, remove Chrome lockfiles, and clean temp dir."""
        with self._lock:
            lease = self._leases.pop(lease_id, None)
            if lease is None:
                return {
                    "ok": True,
                    "released": False,
                    "lease_id": lease_id,
                    "removed_lockfiles": [],
                    "removed_profile_dir": False,
                }
            if lease.headroom_lease_id is not None:
                self._headroom_broker.release_lease(lease.headroom_lease_id)
            profile_path = Path(lease.profile_dir)
            removed_lockfiles = clean_chrome_lockfiles(profile_path)
            removed_dir = False
            should_clean = force_cleanup or lease.cleanup_temp_dir
            if (
                should_clean
                and profile_path.exists()
                and _is_within_root(profile_path, self.profile_root)
            ):
                shutil.rmtree(profile_path, ignore_errors=True)
                removed_dir = not profile_path.exists()
            return {
                "ok": True,
                "released": True,
                "lease_id": lease.lease_id,
                "removed_lockfiles": removed_lockfiles,
                "removed_profile_dir": removed_dir,
            }

    def reap_stale_leases(self, *, now: float | None = None) -> dict[str, Any]:
        """Reap leases whose owner PID exited or whose TTL expired."""
        current_now = self._now() if now is None else float(now)
        stale_ids: list[str] = []
        with self._lock:
            for lease_id, lease in self._leases.items():
                expired = lease.expires_at is not None and current_now >= lease.expires_at
                dead_pid = (
                    lease.owner_pid is not None
                    and self._pid_alive_fn is not None
                    and not self._pid_alive_fn(lease.owner_pid)
                )
                if expired or dead_pid:
                    stale_ids.append(lease_id)
        reaped = [self.release_profile(lid) for lid in stale_ids]
        return {
            "ok": True,
            "reaped_count": len(reaped),
            "reaped_lease_ids": stale_ids,
            "active_lease_count": len(self._leases),
        }

    def teardown_all(self) -> dict[str, Any]:
        """Release all active profile leases and clean their lockfiles/temp dirs."""
        with self._lock:
            lease_ids = list(self._leases.keys())
        results = [self.release_profile(lid) for lid in lease_ids]
        return {
            "ok": True,
            "released_count": len(results),
            "active_lease_count": len(self._leases),
        }

    def check_profile_health(
        self,
        profile_dir_or_lease_id: str | Path,
        *,
        stale_lock_age_seconds: float = 300.0,
    ) -> dict[str, Any]:
        """Run a deterministic session-health & lock probe on a lease or profile dir."""
        from fractalpus.desktop_pool.chrome_session_health import probe_profile_health

        with self._lock:
            lease = self._leases.get(str(profile_dir_or_lease_id))
            profile_dir = Path(lease.profile_dir) if lease is not None else Path(profile_dir_or_lease_id)
            owner_pid = lease.owner_pid if lease is not None else None
        report = probe_profile_health(
            profile_dir,
            owner_pid=owner_pid,
            pid_alive_fn=self._pid_alive_fn,
            clock=self._clock,
            stale_lock_age_seconds=stale_lock_age_seconds,
        )
        return report.to_dict()

    def sweep_profile_health(
        self,
        *,
        stale_lock_age_seconds: float = 300.0,
    ) -> dict[str, Any]:
        """Batch-probe the session health of all currently active profile leases."""
        from fractalpus.desktop_pool.chrome_session_health import sweep_pool_health

        with self._lock:
            leases = list(self._leases.values())
        return sweep_pool_health(
            leases,
            pid_alive_fn=self._pid_alive_fn,
            clock=self._clock,
            stale_lock_age_seconds=stale_lock_age_seconds,
        )

    def remediate_stale_profile_locks(
        self,
        profile_dir_or_lease_id: str | Path,
        *,
        stale_lock_age_seconds: float = 300.0,
    ) -> dict[str, Any]:
        """Safely remove stale Chrome lockfiles for a lease or profile directory."""
        from fractalpus.desktop_pool.chrome_session_health import remediate_stale_locks

        with self._lock:
            lease = self._leases.get(str(profile_dir_or_lease_id))
            profile_dir = Path(lease.profile_dir) if lease is not None else Path(profile_dir_or_lease_id)
            owner_pid = lease.owner_pid if lease is not None else None
        report = remediate_stale_locks(
            profile_dir,
            owner_pid=owner_pid,
            pid_alive_fn=self._pid_alive_fn,
            clock=self._clock,
            stale_lock_age_seconds=stale_lock_age_seconds,
        )
        return report.to_dict()

    def snapshot(self) -> dict[str, Any]:
        """Return a point-in-time snapshot of all active profile leases."""
        with self._lock:
            leases = [lease.to_dict() for lease in self._leases.values()]
            return {
                "active_lease_count": len(leases),
                "input_policy": HARDWARE_INPUT_POLICY,
                "profile_root": _normalize_slash_path(str(self.profile_root)),
                "workspace": self.workspace,
                "leases": leases,
                "timestamp": self._now(),
            }
