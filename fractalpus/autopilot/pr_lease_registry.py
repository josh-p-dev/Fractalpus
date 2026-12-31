"""Atomic cross-process PR lease registry and serialized main-merge lock.

Pure Python 3.10+ stdlib implementation with zero import-time side effects.
Provides cross-process + cross-thread exclusive PR claims, TTL-based renewal
and stale-lease reclamation, legacy pipe-delimited `.claim` compatibility,
and a self-healing serialized main-merge lock.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import fnmatch
import json
import math
import os
from pathlib import Path
import random
import re
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Sequence
import uuid

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

if os.name == "nt":
    import msvcrt
else:
    import fcntl

PR_LEASE_SCHEMA_VERSION = "pr_lease.v1"

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}

_ISO_FRAC_RE = re.compile(r"(\.\d+)(?=(?:[Zz]|[+-]\d{2}:?\d{2})?$)")
_PR_CLAIM_FILE_RE = re.compile(r"^pr_(\d+)\.claim$")


def _get_thread_lock(lock_path: Path) -> threading.Lock:
    key = str(lock_path.resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_timestamp(raw: str) -> float:
    text = raw.strip()
    if not text:
        raise ValueError("Empty timestamp")

    def _norm_frac(match: re.Match[str]) -> str:
        digits = match.group(1)[1:]
        if len(digits) > 6:
            digits = digits[:6]
        else:
            digits = digits.ljust(6, "0")
        return f".{digits}"

    normalized = _ISO_FRAC_RE.sub(_norm_frac, text)
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _validate_pr_number(pr_number: int) -> int:
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise ValueError(f"pr_number must be a positive int, got {pr_number!r}")
    return pr_number


def _extract_ops_runtime_dir(config: Any) -> str | None:
    if not isinstance(config, Mapping):
        return None
    paths = config.get("paths")
    if not isinstance(paths, Mapping):
        return None
    val = paths.get("ops_runtime_dir")
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def resolve_default_leases_dir(repo_root: Path | str | None = None) -> Path:
    """Resolve the default PR leases directory.

    Precedence:
    1. ``FRACTALPUS_OPS_DIR`` environment variable (if non-empty) -> ``<val>/cos_pr_leases``.
    2. ``paths.ops_runtime_dir`` from ``<repo_root>/.ops/fractalpus.json`` or
       ``fractalpus.config_loader.load_config`` (fail-open) -> ``<ops_runtime_dir>/cos_pr_leases``.
    3. Fallback to ``<repo_root>/.ops/cos_pr_leases`` (``Path.cwd()`` if ``repo_root`` is None).
    """
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        return Path(env_ops).expanduser() / "cos_pr_leases"

    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()

    # Check <repo_root>/.ops/fractalpus.json directly first.
    ops_cfg_path = root / ".ops" / "fractalpus.json"
    if ops_cfg_path.is_file():
        try:
            raw = json.loads(ops_cfg_path.read_text(encoding="utf-8"))
            ops_dir = _extract_ops_runtime_dir(raw)
            if ops_dir:
                p = Path(ops_dir).expanduser()
                if not p.is_absolute():
                    p = root / p
                return p / "cos_pr_leases"
        except Exception:
            pass

    # Fail-open check via fractalpus.config_loader.load_config (covers fractalpus.config.json).
    try:
        from fractalpus import config_loader  # type: ignore[import-not-found]

        load_fn = getattr(config_loader, "load_config", None)
        if callable(load_fn):
            try:
                cfg = load_fn(root)
            except TypeError:
                cfg = load_fn()
            ops_dir = _extract_ops_runtime_dir(cfg)
            if ops_dir:
                p = Path(ops_dir).expanduser()
                if not p.is_absolute():
                    p = root / p
                return p / "cos_pr_leases"
    except Exception:
        pass

    return root / ".ops" / "cos_pr_leases"


@dataclass
class PRLease:
    schema_version: str
    pr_number: int
    shard_id: str
    conversation_id: str
    lease_token: str
    acquired_at: float
    acquired_utc: str
    expires_at: float
    expires_utc: str
    ttl_sec: float
    renew_count: int = 0
    action: str = "review_and_merge"
    pid: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)
    legacy_format: bool = False

    def is_expired(self, now: float | None = None) -> bool:
        if not math.isfinite(self.expires_at):
            return True
        current = time.time() if now is None else float(now)
        return current >= self.expires_at

    def remaining_sec(self, now: float | None = None) -> float:
        current = time.time() if now is None else float(now)
        return max(0.0, self.expires_at - current)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "pr_number": self.pr_number,
            "shard_id": self.shard_id,
            "conversation_id": self.conversation_id,
            "lease_token": self.lease_token,
            "acquired_at": self.acquired_at,
            "acquired_utc": self.acquired_utc,
            "expires_at": self.expires_at,
            "expires_utc": self.expires_utc,
            "ttl_sec": self.ttl_sec,
            "renew_count": self.renew_count,
            "action": self.action,
            "pid": self.pid,
            "metadata": dict(self.metadata),
            "legacy_format": self.legacy_format,
        }

    def _to_storage_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "pr_number": self.pr_number,
            "shard_id": self.shard_id,
            "conversation_id": self.conversation_id,
            "lease_token": self.lease_token,
            "acquired_at": self.acquired_at,
            "acquired_utc": self.acquired_utc,
            "expires_at": self.expires_at,
            "expires_utc": self.expires_utc,
            "ttl_sec": self.ttl_sec,
            "renew_count": self.renew_count,
            "action": self.action,
            "pid": self.pid,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PRLease:
        raw_pr = data["pr_number"]
        if isinstance(raw_pr, bool):
            raise ValueError(f"pr_number must be a positive int, got {raw_pr!r}")
        pr_number = _validate_pr_number(int(raw_pr))
        shard_id = str(data["shard_id"]).strip()
        if not shard_id:
            raise ValueError("shard_id must be a non-empty string")
        lease_token = str(data["lease_token"]).strip()
        if not lease_token:
            raise ValueError("lease_token must be a non-empty string")
        acquired_at = float(data["acquired_at"])
        ttl_sec = float(data.get("ttl_sec", 300.0))
        expires_at = float(data.get("expires_at", acquired_at + ttl_sec))
        if not (math.isfinite(acquired_at) and math.isfinite(ttl_sec) and math.isfinite(expires_at)):
            raise ValueError("lease timestamps and ttl_sec must be finite floats")
        if ttl_sec <= 0:
            raise ValueError(f"ttl_sec must be positive, got {ttl_sec!r}")
        acquired_utc = str(data.get("acquired_utc") or _utc_iso(acquired_at))
        expires_utc = str(data.get("expires_utc") or _utc_iso(expires_at))
        raw_meta = data.get("metadata")
        metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        return cls(
            schema_version=str(data.get("schema_version") or PR_LEASE_SCHEMA_VERSION),
            pr_number=pr_number,
            shard_id=shard_id,
            conversation_id=str(data.get("conversation_id") or ""),
            lease_token=lease_token,
            acquired_at=acquired_at,
            acquired_utc=acquired_utc,
            expires_at=expires_at,
            expires_utc=expires_utc,
            ttl_sec=ttl_sec,
            renew_count=int(data.get("renew_count", 0)),
            action=str(data.get("action") or "review_and_merge"),
            pid=int(data.get("pid", 0)),
            metadata=metadata,
            legacy_format=bool(data.get("legacy_format", False)),
        )


@dataclass
class LeaseClaimResult:
    acquired: bool
    pr_number: int
    shard_id: str
    reason: str
    lease: PRLease | None = None
    holder: PRLease | None = None
    reclaimed_stale: bool = False
    lease_token: str = ""
    claim_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "acquired": self.acquired,
            "pr_number": self.pr_number,
            "shard_id": self.shard_id,
            "reason": self.reason,
            "lease": self.lease.to_dict() if self.lease is not None else None,
            "holder": self.holder.to_dict() if self.holder is not None else None,
            "reclaimed_stale": self.reclaimed_stale,
            "lease_token": self.lease_token,
            "claim_path": self.claim_path,
        }


@dataclass
class MainMergeLockReceipt:
    acquired: bool
    shard_id: str
    pr_number: int | None
    lock_token: str
    acquired_at: float
    acquired_utc: str
    expires_at: float
    expires_utc: str
    reclaimed_stale: bool
    wait_sec: float
    lock_path: str
    pid: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "acquired": self.acquired,
            "shard_id": self.shard_id,
            "pr_number": self.pr_number,
            "lock_token": self.lock_token,
            "acquired_at": self.acquired_at,
            "acquired_utc": self.acquired_utc,
            "expires_at": self.expires_at,
            "expires_utc": self.expires_utc,
            "reclaimed_stale": self.reclaimed_stale,
            "wait_sec": self.wait_sec,
            "lock_path": self.lock_path,
            "pid": self.pid,
        }


@dataclass
class LeaseArbitrationDecision:
    pr_number: int
    shard_id: str
    granted: bool
    action: str
    reason: str
    conflict_pr: int = 0
    conflicting_globs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pr_number": self.pr_number,
            "shard_id": self.shard_id,
            "granted": self.granted,
            "action": self.action,
            "reason": self.reason,
            "conflict_pr": self.conflict_pr,
            "conflicting_globs": list(self.conflicting_globs),
        }


@dataclass
class LeaseArbitrationReceipt:
    backend: str
    latency_ms: float
    binary_path: str
    fallback_reason: str = ""
    decisions: list[LeaseArbitrationDecision] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "latency_ms": self.latency_ms,
            "binary_path": self.binary_path,
            "fallback_reason": self.fallback_reason,
            "decisions": [d.to_dict() for d in self.decisions],
        }


def _globs_overlap(a: str, b: str) -> bool:
    if a == b:
        return True
    if ("*" in a or "?" in a) and fnmatch.fnmatchcase(b, a):
        return True
    if ("*" in b or "?" in b) and fnmatch.fnmatchcase(a, b):
        return True
    return False


def _overlapping_globs(req_globs: Sequence[str], held_globs: Sequence[str]) -> list[str]:
    if not req_globs or not held_globs:
        return []
    hits: set[str] = set()
    for rg in req_globs:
        for hg in held_globs:
            if _globs_overlap(rg, hg):
                hits.add(rg)
                break
    return sorted(hits)


def parse_legacy_claim_text(
    text: str,
    pr_number: int,
    *,
    default_ttl_sec: float = 300.0,
) -> PRLease | None:
    """Parse legacy pipe-delimited claim text into a PRLease.

    Expected format: ``<conversation_id>|<shard_id>|<iso8601_timestamp>``
    (supports Windows 7-digit fractional seconds and timezone offsets or ``Z``).
    """
    stripped = text.strip()
    if not stripped:
        return None
    first_line = stripped.splitlines()[0].strip()
    parts = first_line.split("|")
    if len(parts) < 3:
        return None
    conversation_id = parts[0].strip()
    shard_id = parts[1].strip()
    ts_raw = parts[2].strip()
    if not conversation_id or not shard_id or not ts_raw:
        return None
    try:
        acquired_at = _parse_iso_timestamp(ts_raw)
    except ValueError:
        return None

    ttl = float(default_ttl_sec)
    expires_at = acquired_at + ttl
    return PRLease(
        schema_version=PR_LEASE_SCHEMA_VERSION,
        pr_number=int(pr_number),
        shard_id=shard_id,
        conversation_id=conversation_id,
        lease_token=f"legacy:{conversation_id}",
        acquired_at=acquired_at,
        acquired_utc=_utc_iso(acquired_at),
        expires_at=expires_at,
        expires_utc=_utc_iso(expires_at),
        ttl_sec=ttl,
        renew_count=0,
        action="review_and_merge",
        pid=0,
        metadata={},
        legacy_format=True,
    )


def _atomic_create_new(target: Path, payload_bytes: bytes) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(target), flags, 0o600)
    try:
        view = memoryview(payload_bytes)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_replace(target: Path, payload_bytes: bytes) -> None:
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(payload_bytes)
            tmp.flush()
            os.fsync(tmp.fileno())

        # Brief retry loop for Windows PermissionError when an unlocked reader
        # transiently holds a handle to target.
        for attempt in range(20):
            try:
                os.replace(tmp_path, str(target))
                tmp_path = None
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.005 + random.uniform(0.0, 0.01))
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _safe_unlink(target: Path) -> bool:
    for attempt in range(20):
        try:
            os.unlink(str(target))
            return True
        except FileNotFoundError:
            return False
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.005 + random.uniform(0.0, 0.01))
    return False


@contextmanager
def _exclusive_sidecar_lock(lock_path: Path, timeout_sec: float) -> Iterator[None]:
    """Acquire both a process-local threading.Lock and an OS-level file lock."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    tlock = _get_thread_lock(lock_path)

    acquired_thread = False
    while True:
        remaining = deadline - time.monotonic()
        if tlock.acquire(timeout=max(0.0, min(0.05, remaining))):
            acquired_thread = True
            break
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for thread lock on {lock_path}")

    fd: int | None = None
    os_locked = False
    try:
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(str(lock_path), flags, 0o600)

        if os.name == "nt":
            if os.fstat(fd).st_size == 0:
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, b"0")

        while True:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os_locked = True
                break
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for OS lock on {lock_path}")
                time.sleep(0.005 + random.uniform(0.0, 0.015))

        yield
    finally:
        if os_locked and fd is not None:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if acquired_thread:
            tlock.release()


class PRLeaseRegistry:
    """Filesystem-backed atomic PR lease registry and main-merge lock."""

    def __init__(
        self,
        leases_dir: Path | str | None = None,
        *,
        repo_root: Path | str | None = None,
        default_ttl_sec: float = 300.0,
        lock_timeout_sec: float = 5.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if leases_dir is not None:
            self.leases_dir = Path(leases_dir).expanduser()
        else:
            self.leases_dir = resolve_default_leases_dir(repo_root=repo_root)
        self.default_ttl_sec = float(default_ttl_sec)
        self.lock_timeout_sec = float(lock_timeout_sec)
        self._clock = clock

    def claim_path(self, pr_number: int) -> Path:
        num = _validate_pr_number(pr_number)
        return self.leases_dir / f"pr_{num}.claim"

    def _sidecar_lock_path(self, pr_number: int) -> Path:
        num = _validate_pr_number(pr_number)
        return self.leases_dir / f".pr_{num}.claim.lock"

    def _read_claim_file(self, path: Path, pr_number: int) -> PRLease | None:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            return None

        stripped = text.strip()
        if not stripped:
            return None

        if stripped.startswith("{"):
            try:
                data = json.loads(stripped)
                if isinstance(data, Mapping):
                    return PRLease.from_dict(data)
            except (ValueError, KeyError, TypeError):
                return None

        return parse_legacy_claim_text(
            stripped,
            pr_number,
            default_ttl_sec=self.default_ttl_sec,
        )

    def _serialize_lease(self, lease: PRLease) -> bytes:
        return (json.dumps(lease._to_storage_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")

    def claim_pr(
        self,
        pr_number: int,
        shard_id: str,
        *,
        conversation_id: str = "",
        ttl_sec: float | None = None,
        action: str = "review_and_merge",
        metadata: dict[str, Any] | None = None,
        allow_same_owner_reenter: bool = False,
        lease_token: str = "",
    ) -> LeaseClaimResult:
        num = _validate_pr_number(pr_number)
        if not shard_id or not shard_id.strip():
            raise ValueError("shard_id must be a non-empty string")
        ttl = self.default_ttl_sec if ttl_sec is None else float(ttl_sec)
        if ttl <= 0:
            raise ValueError(f"ttl_sec must be positive, got {ttl!r}")

        self.leases_dir.mkdir(parents=True, exist_ok=True)
        target = self.claim_path(num)
        lock_path = self._sidecar_lock_path(num)

        with _exclusive_sidecar_lock(lock_path, self.lock_timeout_sec):
            now = float(self._clock())
            target_exists = target.exists()
            existing = self._read_claim_file(target, num) if target_exists else None

            if target_exists and existing is None:
                return LeaseClaimResult(
                    acquired=False,
                    pr_number=num,
                    shard_id=shard_id,
                    reason="corrupt_lease",
                    lease=None,
                    holder=None,
                    reclaimed_stale=False,
                    lease_token="",
                    claim_path=str(target),
                )

            if existing is not None and not existing.is_expired(now):
                if (
                    allow_same_owner_reenter
                    and existing.shard_id == shard_id
                    and lease_token
                    and existing.lease_token == lease_token
                ):
                    updated = PRLease(
                        schema_version=PR_LEASE_SCHEMA_VERSION,
                        pr_number=num,
                        shard_id=shard_id,
                        conversation_id=conversation_id or existing.conversation_id,
                        lease_token=existing.lease_token,
                        acquired_at=existing.acquired_at,
                        acquired_utc=existing.acquired_utc,
                        expires_at=now + ttl,
                        expires_utc=_utc_iso(now + ttl),
                        ttl_sec=ttl,
                        renew_count=existing.renew_count + 1,
                        action=action,
                        pid=os.getpid(),
                        metadata=dict(metadata) if metadata is not None else dict(existing.metadata),
                        legacy_format=False,
                    )
                    _atomic_replace(target, self._serialize_lease(updated))
                    return LeaseClaimResult(
                        acquired=True,
                        pr_number=num,
                        shard_id=shard_id,
                        reason="reentered",
                        lease=updated,
                        holder=updated,
                        reclaimed_stale=False,
                        lease_token=updated.lease_token,
                        claim_path=str(target),
                    )
                return LeaseClaimResult(
                    acquired=False,
                    pr_number=num,
                    shard_id=shard_id,
                    reason="lease_held",
                    lease=None,
                    holder=existing,
                    reclaimed_stale=False,
                    lease_token="",
                    claim_path=str(target),
                )

            reclaimed_stale = existing is not None or target.exists()
            new_lease = PRLease(
                schema_version=PR_LEASE_SCHEMA_VERSION,
                pr_number=num,
                shard_id=shard_id,
                conversation_id=conversation_id,
                lease_token=uuid.uuid4().hex,
                acquired_at=now,
                acquired_utc=_utc_iso(now),
                expires_at=now + ttl,
                expires_utc=_utc_iso(now + ttl),
                ttl_sec=ttl,
                renew_count=0,
                action=action,
                pid=os.getpid(),
                metadata=dict(metadata) if metadata is not None else {},
                legacy_format=False,
            )
            payload = self._serialize_lease(new_lease)

            if not reclaimed_stale:
                try:
                    _atomic_create_new(target, payload)
                except FileExistsError:
                    # Race with an external non-locking writer; re-check once.
                    raced = self._read_claim_file(target, num)
                    if raced is None:
                        return LeaseClaimResult(
                            acquired=False,
                            pr_number=num,
                            shard_id=shard_id,
                            reason="corrupt_lease",
                            lease=None,
                            holder=None,
                            reclaimed_stale=False,
                            lease_token="",
                            claim_path=str(target),
                        )
                    if not raced.is_expired(now):
                        return LeaseClaimResult(
                            acquired=False,
                            pr_number=num,
                            shard_id=shard_id,
                            reason="lease_held",
                            lease=None,
                            holder=raced,
                            reclaimed_stale=False,
                            lease_token="",
                            claim_path=str(target),
                        )
                    reclaimed_stale = True
                    _atomic_replace(target, payload)
            else:
                _atomic_replace(target, payload)

            return LeaseClaimResult(
                acquired=True,
                pr_number=num,
                shard_id=shard_id,
                reason="reclaimed_stale" if reclaimed_stale else "acquired",
                lease=new_lease,
                holder=new_lease,
                reclaimed_stale=reclaimed_stale,
                lease_token=new_lease.lease_token,
                claim_path=str(target),
            )

    def validate_lease(
        self, pr_number: int, shard_id: str, *, lease_token: str
    ) -> LeaseClaimResult:
        """Validate a routed lease under its sidecar lock without extending its TTL."""
        return self._check_active_lease(pr_number, shard_id, lease_token, ttl=None)

    def renew_lease(
        self,
        pr_number: int,
        shard_id: str,
        *,
        lease_token: str = "",
        ttl_sec: float | None = None,
    ) -> LeaseClaimResult:
        ttl = self.default_ttl_sec if ttl_sec is None else float(ttl_sec)
        if ttl <= 0:
            raise ValueError(f"ttl_sec must be positive, got {ttl!r}")
        return self._check_active_lease(pr_number, shard_id, lease_token, ttl=ttl)

    def _check_active_lease(
        self, pr_number: int, shard_id: str, lease_token: str, *, ttl: float | None
    ) -> LeaseClaimResult:
        num = _validate_pr_number(pr_number)
        target = self.claim_path(num)
        lock_path = self._sidecar_lock_path(num)

        with _exclusive_sidecar_lock(lock_path, self.lock_timeout_sec):
            now = float(self._clock())
            target_exists = target.exists()
            existing = self._read_claim_file(target, num) if target_exists else None

            if target_exists and existing is None:
                return LeaseClaimResult(
                    acquired=False,
                    pr_number=num,
                    shard_id=shard_id,
                    reason="corrupt_lease",
                    lease=None,
                    holder=None,
                    reclaimed_stale=False,
                    lease_token="",
                    claim_path=str(target),
                )
            if existing is None:
                return LeaseClaimResult(
                    acquired=False,
                    pr_number=num,
                    shard_id=shard_id,
                    reason="not_found",
                    lease=None,
                    holder=None,
                    reclaimed_stale=False,
                    lease_token="",
                    claim_path=str(target),
                )
            if existing.is_expired(now):
                return LeaseClaimResult(
                    acquired=False,
                    pr_number=num,
                    shard_id=shard_id,
                    reason="lease_expired",
                    lease=None,
                    holder=existing,
                    reclaimed_stale=False,
                    lease_token="",
                    claim_path=str(target),
                )
            if existing.shard_id != shard_id:
                return LeaseClaimResult(
                    acquired=False,
                    pr_number=num,
                    shard_id=shard_id,
                    reason="owner_mismatch",
                    lease=None,
                    holder=existing,
                    reclaimed_stale=False,
                    lease_token="",
                    claim_path=str(target),
                )
            if not lease_token or existing.lease_token != lease_token:
                return LeaseClaimResult(
                    acquired=False,
                    pr_number=num,
                    shard_id=shard_id,
                    reason="token_mismatch",
                    lease=None,
                    holder=existing,
                    reclaimed_stale=False,
                    lease_token="",
                    claim_path=str(target),
                )

            if ttl is None:
                return LeaseClaimResult(
                    acquired=True,
                    pr_number=num,
                    shard_id=shard_id,
                    reason="validated",
                    lease=existing,
                    holder=existing,
                    reclaimed_stale=False,
                    lease_token=existing.lease_token,
                    claim_path=str(target),
                )
            renewed = PRLease(
                schema_version=PR_LEASE_SCHEMA_VERSION,
                pr_number=num,
                shard_id=existing.shard_id,
                conversation_id=existing.conversation_id,
                lease_token=existing.lease_token,
                acquired_at=existing.acquired_at,
                acquired_utc=existing.acquired_utc,
                expires_at=now + ttl,
                expires_utc=_utc_iso(now + ttl),
                ttl_sec=ttl,
                renew_count=existing.renew_count + 1,
                action=existing.action,
                pid=os.getpid(),
                metadata=dict(existing.metadata),
                legacy_format=False,
            )
            _atomic_replace(target, self._serialize_lease(renewed))
            return LeaseClaimResult(
                acquired=True,
                pr_number=num,
                shard_id=shard_id,
                reason="renewed",
                lease=renewed,
                holder=renewed,
                reclaimed_stale=False,
                lease_token=renewed.lease_token,
                claim_path=str(target),
            )

    def release_lease(
        self,
        pr_number: int,
        shard_id: str,
        *,
        lease_token: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        num = _validate_pr_number(pr_number)
        target = self.claim_path(num)
        lock_path = self._sidecar_lock_path(num)

        with _exclusive_sidecar_lock(lock_path, self.lock_timeout_sec):
            existing = self._read_claim_file(target, num) if target.exists() else None
            if existing is None:
                if force and target.exists():
                    _safe_unlink(target)
                    return {
                        "released": True,
                        "pr_number": num,
                        "shard_id": shard_id,
                        "reason": "force_released",
                        "holder": None,
                    }
                return {
                    "released": False,
                    "pr_number": num,
                    "shard_id": shard_id,
                    "reason": "not_found",
                    "holder": None,
                }

            if not force:
                if existing.shard_id != shard_id:
                    return {
                        "released": False,
                        "pr_number": num,
                        "shard_id": shard_id,
                        "reason": "owner_mismatch",
                        "holder": existing.to_dict(),
                    }
                if not lease_token or existing.lease_token != lease_token:
                    return {
                        "released": False,
                        "pr_number": num,
                        "shard_id": shard_id,
                        "reason": "token_mismatch",
                        "holder": existing.to_dict(),
                    }

            _safe_unlink(target)
            return {
                "released": True,
                "pr_number": num,
                "shard_id": shard_id,
                "reason": "force_released" if force else "released",
                "holder": existing.to_dict(),
            }

    def handoff_lease(
        self,
        pr_number: int,
        from_token: str,
        to_shard_id: str,
        to_conversation_id: str,
        *,
        ttl_sec: float | None = None,
        owned_globs: Sequence[str] | None = None,
    ) -> LeaseClaimResult:
        """Atomically hand off an active PR lease when ``from_token`` matches the holder."""
        num = _validate_pr_number(pr_number)
        if not to_shard_id or not to_shard_id.strip():
            raise ValueError("to_shard_id must be a non-empty string")
        ttl = self.default_ttl_sec if ttl_sec is None else float(ttl_sec)
        if ttl <= 0:
            raise ValueError(f"ttl_sec must be positive, got {ttl!r}")

        target = self.claim_path(num)
        lock_path = self._sidecar_lock_path(num)

        with _exclusive_sidecar_lock(lock_path, self.lock_timeout_sec):
            now = float(self._clock())
            target_exists = target.exists()
            existing = self._read_claim_file(target, num) if target_exists else None

            if target_exists and existing is None:
                return LeaseClaimResult(
                    acquired=False,
                    pr_number=num,
                    shard_id=to_shard_id,
                    reason="corrupt_lease",
                    lease=None,
                    holder=None,
                    reclaimed_stale=False,
                    lease_token="",
                    claim_path=str(target),
                )
            if existing is None:
                return LeaseClaimResult(
                    acquired=False,
                    pr_number=num,
                    shard_id=to_shard_id,
                    reason="not_found",
                    lease=None,
                    holder=None,
                    reclaimed_stale=False,
                    lease_token="",
                    claim_path=str(target),
                )
            if existing.is_expired(now):
                return LeaseClaimResult(
                    acquired=False,
                    pr_number=num,
                    shard_id=to_shard_id,
                    reason="lease_expired",
                    lease=None,
                    holder=existing,
                    reclaimed_stale=False,
                    lease_token="",
                    claim_path=str(target),
                )
            if not from_token or existing.lease_token != from_token:
                return LeaseClaimResult(
                    acquired=False,
                    pr_number=num,
                    shard_id=to_shard_id,
                    reason="token_mismatch",
                    lease=None,
                    holder=existing,
                    reclaimed_stale=False,
                    lease_token="",
                    claim_path=str(target),
                )

            new_meta = dict(existing.metadata)
            if owned_globs is not None:
                new_meta["owned_globs"] = [str(g) for g in owned_globs]
            new_meta["handed_off_from"] = existing.shard_id

            handed = PRLease(
                schema_version=PR_LEASE_SCHEMA_VERSION,
                pr_number=num,
                shard_id=to_shard_id,
                conversation_id=to_conversation_id,
                lease_token=uuid.uuid4().hex,
                acquired_at=now,
                acquired_utc=_utc_iso(now),
                expires_at=now + ttl,
                expires_utc=_utc_iso(now + ttl),
                ttl_sec=ttl,
                renew_count=0,
                action=existing.action,
                pid=os.getpid(),
                metadata=new_meta,
                legacy_format=False,
            )
            _atomic_replace(target, self._serialize_lease(handed))
            return LeaseClaimResult(
                acquired=True,
                pr_number=num,
                shard_id=to_shard_id,
                reason="handed_off",
                lease=handed,
                holder=handed,
                reclaimed_stale=False,
                lease_token=handed.lease_token,
                claim_path=str(target),
            )

    def arbitrate_pr_leases(
        self,
        requests: Sequence[Mapping[str, Any]],
        *,
        now: float | None = None,
        force_python: bool = False,
    ) -> LeaseArbitrationReceipt:
        """Arbitrate PR lease requests via S0 ``train_queue_s0`` with Python fallback."""
        current_now = float(self._clock()) if now is None else float(now)
        all_leases = self.list_leases(include_expired=True)
        active_leases_payload = [
            {
                "pr_number": lease.pr_number,
                "shard_id": lease.shard_id,
                "lease_token": lease.lease_token,
                "expires_at": float(lease.expires_at),
                "owned_globs": [str(g) for g in (lease.metadata.get("owned_globs") or [])],
            }
            for lease in all_leases
        ]
        requests_payload = [
            {
                "pr_number": int(req["pr_number"]),
                "shard_id": str(req["shard_id"]),
                "owned_globs": [str(g) for g in (req.get("owned_globs") or [])],
                "priority": int(req.get("priority", 0)),
                "handoff_from_token": str(req.get("handoff_from_token") or ""),
            }
            for req in requests
        ]

        bin_path: Path | None = None
        fallback_reason = "force_python"
        if not force_python:
            try:
                from fractalpus.autopilot.merge_train_v2 import resolve_train_queue_s0_binary

                bin_path = resolve_train_queue_s0_binary()
            except Exception:
                bin_path = None

            if bin_path is None:
                fallback_reason = "binary_not_found"
            else:
                t0 = time.perf_counter()
                try:
                    proc = subprocess.run(
                        [str(bin_path), "arbitrate"],
                        input=json.dumps(
                            {
                                "now": current_now,
                                "active_leases": active_leases_payload,
                                "requests": requests_payload,
                            }
                        ),
                        capture_output=True,
                        text=True,
                        timeout=5.0,
                        check=False,
                        **windows_silent_subprocess_kwargs(),
                    )
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                    if proc.returncode == 0:
                        parsed = json.loads(proc.stdout)
                        if isinstance(parsed, dict) and parsed.get("ok") is True:
                            decisions: list[LeaseArbitrationDecision] = []
                            for item in parsed.get("decisions", []):
                                if isinstance(item, Mapping):
                                    decisions.append(
                                        LeaseArbitrationDecision(
                                            pr_number=int(item.get("pr_number", 0)),
                                            shard_id=str(item.get("shard_id", "")),
                                            granted=bool(item.get("granted", False)),
                                            action=str(item.get("action", "")),
                                            reason=str(item.get("reason", "")),
                                            conflict_pr=int(item.get("conflict_pr", 0)),
                                            conflicting_globs=[
                                                str(g) for g in (item.get("conflicting_globs") or [])
                                            ],
                                        )
                                    )
                            return LeaseArbitrationReceipt(
                                backend="blood_s0",
                                latency_ms=latency_ms,
                                binary_path=str(bin_path),
                                fallback_reason="",
                                decisions=decisions,
                            )
                        fallback_reason = (
                            str(parsed.get("error_code") or "invalid_response")
                            if isinstance(parsed, dict)
                            else "invalid_response"
                        )
                    else:
                        fallback_reason = f"exit_code:{proc.returncode}"
                except subprocess.TimeoutExpired:
                    fallback_reason = "timeout"
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    fallback_reason = f"{type(exc).__name__}"

        # Pure-Python arbitration fallback.
        t0 = time.perf_counter()
        live_by_pr: dict[int, dict[str, Any]] = {}
        expired_prs: set[int] = set()
        for entry in active_leases_payload:
            pr_num = int(entry["pr_number"])
            if float(entry["expires_at"]) <= current_now:
                expired_prs.add(pr_num)
            else:
                live_by_pr[pr_num] = entry

        sorted_requests = sorted(
            requests_payload,
            key=lambda r: (-int(r["priority"]), int(r["pr_number"])),
        )
        granted_globs: list[tuple[int, list[str]]] = []
        decisions_py: list[LeaseArbitrationDecision] = []

        for req in sorted_requests:
            pr_num = int(req["pr_number"])
            shard_id = str(req["shard_id"])
            req_globs = list(req["owned_globs"])
            handoff_token = str(req["handoff_from_token"])

            holder = live_by_pr.get(pr_num)
            if holder is not None:
                if handoff_token and handoff_token == str(holder["lease_token"]):
                    decisions_py.append(
                        LeaseArbitrationDecision(
                            pr_number=pr_num,
                            shard_id=shard_id,
                            granted=True,
                            action="handoff",
                            reason="handoff_approved",
                        )
                    )
                    granted_globs.append((pr_num, req_globs))
                elif shard_id == str(holder["shard_id"]):
                    decisions_py.append(
                        LeaseArbitrationDecision(
                            pr_number=pr_num,
                            shard_id=shard_id,
                            granted=True,
                            action="renew",
                            reason="same_shard_renew",
                        )
                    )
                    granted_globs.append((pr_num, req_globs))
                else:
                    decisions_py.append(
                        LeaseArbitrationDecision(
                            pr_number=pr_num,
                            shard_id=shard_id,
                            granted=False,
                            action="deny",
                            reason="already_leased",
                            conflict_pr=int(holder["pr_number"]),
                            conflicting_globs=[],
                        )
                    )
                continue

            conflict_pr = 0
            conflicting: list[str] = []
            for other_pr, other_entry in live_by_pr.items():
                if other_pr == pr_num:
                    continue
                ov = _overlapping_globs(req_globs, other_entry["owned_globs"])
                if ov:
                    conflict_pr = other_pr
                    conflicting = ov
                    break

            if not conflict_pr:
                for other_pr, other_globs in granted_globs:
                    if other_pr == pr_num:
                        continue
                    ov = _overlapping_globs(req_globs, other_globs)
                    if ov:
                        conflict_pr = other_pr
                        conflicting = ov
                        break

            if conflict_pr:
                decisions_py.append(
                    LeaseArbitrationDecision(
                        pr_number=pr_num,
                        shard_id=shard_id,
                        granted=False,
                        action="deny",
                        reason="glob_conflict",
                        conflict_pr=conflict_pr,
                        conflicting_globs=conflicting,
                    )
                )
            else:
                action = "reclaim_stale" if pr_num in expired_prs else "grant"
                decisions_py.append(
                    LeaseArbitrationDecision(
                        pr_number=pr_num,
                        shard_id=shard_id,
                        granted=True,
                        action=action,
                        reason="granted",
                    )
                )
                granted_globs.append((pr_num, req_globs))

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return LeaseArbitrationReceipt(
            backend="python_fallback",
            latency_ms=latency_ms,
            binary_path=str(bin_path) if bin_path is not None else "",
            fallback_reason=fallback_reason,
            decisions=decisions_py,
        )

    def inspect_lease(self, pr_number: int) -> PRLease | None:
        num = _validate_pr_number(pr_number)
        target = self.claim_path(num)
        if not target.exists():
            return None
        return self._read_claim_file(target, num)

    def list_leases(self, *, include_expired: bool = False) -> list[PRLease]:
        if not self.leases_dir.is_dir():
            return []
        now = float(self._clock())
        leases: list[PRLease] = []
        for entry in sorted(self.leases_dir.iterdir(), key=lambda p: p.name):
            match = _PR_CLAIM_FILE_RE.match(entry.name)
            if not match or not entry.is_file():
                continue
            pr_num = int(match.group(1))
            lease = self._read_claim_file(entry, pr_num)
            if lease is None:
                continue
            if not include_expired and lease.is_expired(now):
                continue
            leases.append(lease)
        leases.sort(key=lambda item: item.pr_number)
        return leases

    def evict_stale_lease(
        self,
        pr_number: int,
        *,
        expected_lease_token: str | None = None,
        expected_mtime_ns: int | None = None,
        expected_size: int | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Fail-closed atomic CAS/mtime-verified eviction of a stale PR lease.

        Refuses to unlink if the lease is active, its token changed, its mtime_ns
        or byte size changed, or the file mutated between read and unlink.
        """
        num = _validate_pr_number(pr_number)
        target = self.claim_path(num)
        lock_path = self._sidecar_lock_path(num)

        with _exclusive_sidecar_lock(lock_path, self.lock_timeout_sec):
            current_now = float(self._clock()) if now is None else float(now)
            try:
                stat_before = os.stat(str(target))
            except FileNotFoundError:
                return {
                    "evicted": False,
                    "pr_number": num,
                    "reason": "not_found",
                    "holder": None,
                }
            except OSError:
                return {
                    "evicted": False,
                    "pr_number": num,
                    "reason": "stat_failed",
                    "holder": None,
                }

            if expected_mtime_ns is not None and stat_before.st_mtime_ns != expected_mtime_ns:
                return {
                    "evicted": False,
                    "pr_number": num,
                    "reason": "mtime_mismatch",
                    "holder": None,
                }
            if expected_size is not None and stat_before.st_size != expected_size:
                return {
                    "evicted": False,
                    "pr_number": num,
                    "reason": "size_mismatch",
                    "holder": None,
                }

            existing = self._read_claim_file(target, num)
            if existing is None:
                return {
                    "evicted": False,
                    "pr_number": num,
                    "reason": "unreadable_lease",
                    "holder": None,
                }
            if not existing.is_expired(current_now):
                return {
                    "evicted": False,
                    "pr_number": num,
                    "reason": "lease_active",
                    "holder": existing.to_dict(),
                }
            if expected_lease_token is not None and existing.lease_token != expected_lease_token:
                return {
                    "evicted": False,
                    "pr_number": num,
                    "reason": "token_mismatch",
                    "holder": existing.to_dict(),
                }

            try:
                stat_after = os.stat(str(target))
            except FileNotFoundError:
                return {
                    "evicted": False,
                    "pr_number": num,
                    "reason": "not_found",
                    "holder": existing.to_dict(),
                }
            if (
                stat_after.st_mtime_ns != stat_before.st_mtime_ns
                or stat_after.st_size != stat_before.st_size
            ):
                return {
                    "evicted": False,
                    "pr_number": num,
                    "reason": "concurrent_modification",
                    "holder": existing.to_dict(),
                }

            if not _safe_unlink(target):
                return {
                    "evicted": False,
                    "pr_number": num,
                    "reason": "already_evicted",
                    "holder": existing.to_dict(),
                }
            return {
                "evicted": True,
                "pr_number": num,
                "reason": "evicted_stale",
                "shard_id": existing.shard_id,
                "lease_token": existing.lease_token,
                "expired_at": existing.expires_at,
                "expired_utc": existing.expires_utc,
                "mtime_ns": stat_before.st_mtime_ns,
            }

    def reap_expired_leases(self) -> list[dict[str, Any]]:
        if not self.leases_dir.is_dir():
            return []
        reaped: list[dict[str, Any]] = []
        candidates: list[tuple[int, Path, str | None, int | None, int | None]] = []
        for entry in sorted(self.leases_dir.iterdir(), key=lambda p: p.name):
            match = _PR_CLAIM_FILE_RE.match(entry.name)
            if match and entry.is_file():
                pr_num = int(match.group(1))
                try:
                    st = os.stat(str(entry))
                    mtime_ns: int | None = st.st_mtime_ns
                    size: int | None = st.st_size
                except OSError:
                    continue
                snapshot = self._read_claim_file(entry, pr_num)
                if snapshot is None:
                    continue
                candidates.append((pr_num, entry, snapshot.lease_token, mtime_ns, size))

        for pr_num, _target, expected_token, expected_mtime_ns, expected_size in candidates:
            outcome = self.evict_stale_lease(
                pr_num,
                expected_lease_token=expected_token,
                expected_mtime_ns=expected_mtime_ns,
                expected_size=expected_size,
            )
            if outcome.get("evicted"):
                reaped.append(
                    {
                        "pr_number": pr_num,
                        "shard_id": outcome["shard_id"],
                        "lease_token": outcome["lease_token"],
                        "expired_at": outcome["expired_at"],
                        "expired_utc": outcome["expired_utc"],
                    }
                )
        return reaped

    @contextmanager
    def main_merge_lock(
        self,
        shard_id: str,
        *,
        pr_number: int | None = None,
        timeout_sec: float = 30.0,
        lease_ttl_sec: float = 30.0,
    ) -> Iterator[MainMergeLockReceipt]:
        if not shard_id or not shard_id.strip():
            raise ValueError("shard_id must be a non-empty string")
        if pr_number is not None:
            _validate_pr_number(pr_number)
        ttl = float(lease_ttl_sec)
        if ttl <= 0:
            raise ValueError(f"lease_ttl_sec must be positive, got {ttl!r}")

        self.leases_dir.mkdir(parents=True, exist_ok=True)
        guard_path = self.leases_dir / ".main_merge.guard.lock"
        meta_path = self.leases_dir / ".main_merge.lock.meta"

        start_mono = time.monotonic()
        deadline = start_mono + max(0.0, float(timeout_sec))
        lock_token = uuid.uuid4().hex
        while True:
            # The OS guard serializes live owners. TTL only recovers abandoned metadata.
            with _exclusive_sidecar_lock(guard_path, max(0.0, deadline - time.monotonic())):
                now = float(self._clock())
                existing_meta: dict[str, Any] | None = None
                if meta_path.exists():
                    try:
                        parsed = json.loads(meta_path.read_text(encoding="utf-8"))
                        if isinstance(parsed, dict):
                            existing_meta = parsed
                    except Exception:
                        existing_meta = None

                stale = False
                can_acquire = False
                if not meta_path.exists():
                    can_acquire = True
                elif existing_meta is None:
                    stale = True
                    can_acquire = True
                else:
                    try:
                        exp = float(existing_meta.get("expires_at", 0.0))
                    except (ValueError, TypeError):
                        exp = 0.0
                    if not math.isfinite(exp) or now >= exp:
                        stale = True
                        can_acquire = True

                if can_acquire:
                    expires_at = now + ttl
                    meta_payload = {
                        "shard_id": shard_id,
                        "pr_number": pr_number,
                        "lock_token": lock_token,
                        "acquired_at": now,
                        "acquired_utc": _utc_iso(now),
                        "expires_at": expires_at,
                        "expires_utc": _utc_iso(expires_at),
                        "pid": os.getpid(),
                    }
                    _atomic_replace(
                        meta_path,
                        (json.dumps(meta_payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                    )
                    receipt = MainMergeLockReceipt(
                        acquired=True,
                        shard_id=shard_id,
                        pr_number=pr_number,
                        lock_token=lock_token,
                        acquired_at=now,
                        acquired_utc=_utc_iso(now),
                        expires_at=expires_at,
                        expires_utc=_utc_iso(expires_at),
                        reclaimed_stale=stale,
                        wait_sec=max(0.0, time.monotonic() - start_mono),
                        lock_path=str(meta_path),
                        pid=os.getpid(),
                    )
                    try:
                        yield receipt
                    finally:
                        try:
                            cur = json.loads(meta_path.read_text(encoding="utf-8"))
                        except (FileNotFoundError, OSError, json.JSONDecodeError):
                            cur = None
                        if isinstance(cur, dict) and cur.get("lock_token") == lock_token:
                            _safe_unlink(meta_path)
                    return

            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out after {timeout_sec}s waiting for main_merge_lock ({meta_path})"
                )
            time.sleep(0.01 + random.uniform(0.0, 0.02))


def claim_pr(
    pr_number: int,
    shard_id: str,
    *,
    leases_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    conversation_id: str = "",
    ttl_sec: float | None = None,
    action: str = "review_and_merge",
    metadata: dict[str, Any] | None = None,
    allow_same_owner_reenter: bool = False,
    lease_token: str = "",
) -> LeaseClaimResult:
    registry = PRLeaseRegistry(leases_dir=leases_dir, repo_root=repo_root)
    return registry.claim_pr(
        pr_number,
        shard_id,
        conversation_id=conversation_id,
        ttl_sec=ttl_sec,
        action=action,
        metadata=metadata,
        allow_same_owner_reenter=allow_same_owner_reenter,
        lease_token=lease_token,
    )


def renew_lease(
    pr_number: int,
    shard_id: str,
    *,
    lease_token: str = "",
    ttl_sec: float | None = None,
    leases_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> LeaseClaimResult:
    registry = PRLeaseRegistry(leases_dir=leases_dir, repo_root=repo_root)
    return registry.renew_lease(
        pr_number,
        shard_id,
        lease_token=lease_token,
        ttl_sec=ttl_sec,
    )


def release_lease(
    pr_number: int,
    shard_id: str,
    *,
    lease_token: str = "",
    force: bool = False,
    leases_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    registry = PRLeaseRegistry(leases_dir=leases_dir, repo_root=repo_root)
    return registry.release_lease(
        pr_number,
        shard_id,
        lease_token=lease_token,
        force=force,
    )


def inspect_lease(
    pr_number: int,
    *,
    leases_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> PRLease | None:
    registry = PRLeaseRegistry(leases_dir=leases_dir, repo_root=repo_root)
    return registry.inspect_lease(pr_number)


def list_leases(
    *,
    include_expired: bool = False,
    leases_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> list[PRLease]:
    registry = PRLeaseRegistry(leases_dir=leases_dir, repo_root=repo_root)
    return registry.list_leases(include_expired=include_expired)


def reap_expired_leases(
    *,
    leases_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> list[dict[str, Any]]:
    registry = PRLeaseRegistry(leases_dir=leases_dir, repo_root=repo_root)
    return registry.reap_expired_leases()


@contextmanager
def main_merge_lock(
    shard_id: str,
    *,
    pr_number: int | None = None,
    timeout_sec: float = 30.0,
    lease_ttl_sec: float = 30.0,
    leases_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> Iterator[MainMergeLockReceipt]:
    registry = PRLeaseRegistry(leases_dir=leases_dir, repo_root=repo_root)
    with registry.main_merge_lock(
        shard_id,
        pr_number=pr_number,
        timeout_sec=timeout_sec,
        lease_ttl_sec=lease_ttl_sec,
    ) as receipt:
        yield receipt


def handoff_lease(
    pr_number: int,
    from_token: str,
    to_shard_id: str,
    to_conversation_id: str,
    *,
    ttl_sec: float | None = None,
    owned_globs: Sequence[str] | None = None,
    leases_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> LeaseClaimResult:
    registry = PRLeaseRegistry(leases_dir=leases_dir, repo_root=repo_root)
    return registry.handoff_lease(
        pr_number,
        from_token,
        to_shard_id,
        to_conversation_id,
        ttl_sec=ttl_sec,
        owned_globs=owned_globs,
    )


def arbitrate_pr_leases(
    requests: Sequence[Mapping[str, Any]],
    *,
    now: float | None = None,
    force_python: bool = False,
    leases_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> LeaseArbitrationReceipt:
    registry = PRLeaseRegistry(leases_dir=leases_dir, repo_root=repo_root)
    return registry.arbitrate_pr_leases(
        requests,
        now=now,
        force_python=force_python,
    )


__all__ = [
    "PR_LEASE_SCHEMA_VERSION",
    "PRLease",
    "LeaseClaimResult",
    "MainMergeLockReceipt",
    "LeaseArbitrationDecision",
    "LeaseArbitrationReceipt",
    "PRLeaseRegistry",
    "resolve_default_leases_dir",
    "parse_legacy_claim_text",
    "claim_pr",
    "renew_lease",
    "release_lease",
    "handoff_lease",
    "arbitrate_pr_leases",
    "inspect_lease",
    "list_leases",
    "reap_expired_leases",
    "main_merge_lock",
]
