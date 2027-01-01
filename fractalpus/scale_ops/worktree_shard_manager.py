"""Deterministic 500-worktree & git object-pool shard manager (ET-1, #8842).

Pure Python 3.10+ stdlib module. Zero invented upper concurrency caps.
All worktree reclamation commands strictly emit ``git worktree remove`` or
``git worktree prune`` and fail closed on destructive shell deletion tokens
or path-traversal inputs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "GitCommandPlan",
    "ShardAllocation",
    "WorktreeLease",
    "WorktreeShardManager",
    "build_worktree_add_plan",
    "build_worktree_prune_plan",
    "build_worktree_remove_plan",
    "compute_shard_bucket",
    "execute_git_command_plan",
    "validate_relative_path",
    "validate_safe_git_command",
]

_DEFAULT_SHARD_COUNT = 16
_LEASE_SCHEMA_VERSION = "1.0"
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_FORBIDDEN_TEXT_SUBSTRINGS = (
    "rm -rf",
    "rm -fr",
    "rm -r",
    "shutil.rmtree",
    "rmdir /s",
    "powershell",
    "cmd.exe",
)
_FORBIDDEN_CMD_TOKENS = frozenset(
    {
        "rm",
        "shutil.rmtree",
        "rmdir",
        "del",
        "rd",
        "-rf",
        "-fr",
        "/s",
        "/q",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "cmd",
        "cmd.exe",
        "bash",
        "sh",
        "zsh",
    }
)


@dataclass(frozen=True)
class ShardAllocation:
    """Deterministic shard assignment for a single worktree slot."""

    slot_key: str
    shard_id: str
    shard_digest: str
    slug: str
    worktree_path: str
    object_pool_path: str


@dataclass(frozen=True)
class WorktreeLease:
    """Persisted lease record binding a worktree slot to an owner and branch."""

    slot_key: str
    shard_id: str
    shard_digest: str
    slug: str
    worktree_path: str
    object_pool_path: str
    branch: str
    owner_id: str
    acquired_utc: str


@dataclass(frozen=True)
class GitCommandPlan:
    """Validated non-shell git command invocation plan."""

    action: str
    args: tuple[str, ...]
    repo_root: str
    target_path: str = ""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _reject_forbidden_text(value: str, label: str) -> None:
    lowered = value.lower()
    for token in _FORBIDDEN_TEXT_SUBSTRINGS:
        if token in lowered:
            raise ValueError(f"Forbidden token {token!r} in {label}")


def _validate_non_empty_text(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a string")
    if not value or not value.strip():
        raise ValueError(f"{label} must not be empty")
    if "\x00" in value or _has_control_chars(value):
        raise ValueError(f"{label} contains forbidden control characters")
    return value


def _sanitize_slug(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw.strip()).strip("-._")
    if not cleaned:
        raise ValueError(f"Cannot derive safe slug from {raw!r}")
    return cleaned


def compute_shard_bucket(key: str, shard_count: int) -> tuple[str, str]:
    """Compute a deterministic SHA-384 shard bucket ``(shard_id, digest)``."""
    _validate_non_empty_text(key, "key")
    if isinstance(shard_count, bool) or not isinstance(shard_count, int) or shard_count < 1:
        raise ValueError("shard_count must be an integer >= 1")
    digest = hashlib.sha384(key.encode("utf-8")).hexdigest()
    bucket_idx = int(digest[:16], 16) % shard_count
    width = max(2, len(str(shard_count - 1)))
    return f"shard-{bucket_idx:0{width}d}", digest


def validate_relative_path(raw: str) -> str:
    """Validate a safe relative path, failing closed on traversal or unsafe tokens."""
    _validate_non_empty_text(raw, "relative_path")
    _reject_forbidden_text(raw, "relative_path")
    if raw.startswith(("/", "\\")) or _WINDOWS_DRIVE_RE.match(raw):
        raise ValueError(f"Absolute path is not allowed: {raw!r}")
    normalized = raw.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part != ""]
    if not parts:
        raise ValueError(f"Empty relative path: {raw!r}")
    for part in parts:
        if part == ".." or part == ".":
            raise ValueError(f"Path traversal segment {part!r} is not allowed in {raw!r}")
        if ":" in part:
            raise ValueError(f"Drive or stream separator is not allowed in {raw!r}")
    return "/".join(parts)


def validate_safe_git_command(cmd: Sequence[str]) -> tuple[str, ...]:
    """Ensure *cmd* is a non-empty safe ``git`` invocation with no destructive tokens."""
    if isinstance(cmd, (str, bytes)) or not isinstance(cmd, Sequence):
        raise TypeError("Git command must be a sequence of string arguments")
    if not cmd:
        raise ValueError("Git command must not be empty")
    args = tuple(_validate_non_empty_text(str(part), "git_arg") for part in cmd)
    if args[0] != "git":
        raise ValueError(f"Command must start with 'git', got {args[0]!r}")
    for arg in args[1:]:
        lowered = arg.lower()
        if lowered in _FORBIDDEN_CMD_TOKENS:
            raise ValueError(f"Forbidden command token {arg!r} in git command")
        _reject_forbidden_text(arg, "git_arg")
    return args


def _validate_path_arg(path: str | Path, label: str) -> Path:
    raw = _validate_non_empty_text(str(path), label)
    _reject_forbidden_text(raw, label)
    return Path(raw).expanduser().resolve()


def build_worktree_add_plan(
    repo_root: str | Path,
    *,
    worktree_path: str | Path,
    branch: str,
    base_ref: str = "HEAD",
) -> GitCommandPlan:
    """Build a validated ``git worktree add`` command plan."""
    repo = _validate_path_arg(repo_root, "repo_root")
    wt = _validate_path_arg(worktree_path, "worktree_path")
    clean_branch = _validate_non_empty_text(branch, "branch")
    _reject_forbidden_text(clean_branch, "branch")
    clean_base = _validate_non_empty_text(base_ref, "base_ref")
    _reject_forbidden_text(clean_base, "base_ref")
    args = validate_safe_git_command(
        ("git", "-C", str(repo), "worktree", "add", "-b", clean_branch, str(wt), clean_base)
    )
    return GitCommandPlan(
        action="worktree_add",
        args=args,
        repo_root=str(repo),
        target_path=str(wt),
    )


def build_worktree_remove_plan(
    repo_root: str | Path,
    *,
    worktree_path: str | Path,
    force: bool = False,
) -> GitCommandPlan:
    """Build a validated ``git worktree remove`` command plan (never ``rm -rf``)."""
    repo = _validate_path_arg(repo_root, "repo_root")
    wt = _validate_path_arg(worktree_path, "worktree_path")
    cmd = ["git", "-C", str(repo), "worktree", "remove"]
    if force:
        cmd.append("--force")
    cmd.append(str(wt))
    args = validate_safe_git_command(cmd)
    return GitCommandPlan(
        action="worktree_remove",
        args=args,
        repo_root=str(repo),
        target_path=str(wt),
    )


def build_worktree_prune_plan(
    repo_root: str | Path,
    *,
    dry_run: bool = False,
) -> GitCommandPlan:
    """Build a validated ``git worktree prune`` command plan."""
    repo = _validate_path_arg(repo_root, "repo_root")
    cmd = ["git", "-C", str(repo), "worktree", "prune"]
    if dry_run:
        cmd.append("--dry-run")
    args = validate_safe_git_command(cmd)
    return GitCommandPlan(
        action="worktree_prune",
        args=args,
        repo_root=str(repo),
    )


def execute_git_command_plan(
    plan: GitCommandPlan,
    *,
    run_cmd: Callable[..., Any] | None = None,
) -> tuple[int, str, str]:
    """Re-validate *plan* and execute it without a shell."""
    args = validate_safe_git_command(plan.args)
    if run_cmd is not None:
        res = run_cmd(list(args))
        if isinstance(res, tuple) and len(res) == 3:
            rc, out, err = res
            return int(rc), str(out or ""), str(err or "")
        if hasattr(res, "returncode"):
            return (
                int(res.returncode),
                str(getattr(res, "stdout", "") or ""),
                str(getattr(res, "stderr", "") or ""),
            )
        raise TypeError(f"Unsupported run_cmd return value: {type(res)!r}")

    proc = subprocess.run(
        list(args),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return int(proc.returncode), str(proc.stdout or ""), str(proc.stderr or "")


def _ensure_within_root(root: Path, candidate: Path, label: str) -> Path:
    resolved_root = root.resolve()
    resolved_candidate = candidate.resolve()
    if resolved_candidate == resolved_root or not resolved_candidate.is_relative_to(resolved_root):
        raise ValueError(f"{label} escapes pool root: {candidate}")
    if candidate.is_symlink():
        raise ValueError(f"{label} must not be a symlink: {candidate}")
    return resolved_candidate


def _atomic_write_json_utf8(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class WorktreeShardManager:
    """Manage deterministic SHA-384 sharded worktree allocations and leases."""

    def __init__(
        self,
        pool_root: str | Path,
        *,
        shard_count: int = _DEFAULT_SHARD_COUNT,
        lease_store_path: str | Path | None = None,
    ) -> None:
        if isinstance(shard_count, bool) or not isinstance(shard_count, int) or shard_count < 1:
            raise ValueError("shard_count must be an integer >= 1")
        self.pool_root = _validate_path_arg(pool_root, "pool_root")
        self.shard_count = shard_count
        self.lease_store_path = (
            _validate_path_arg(lease_store_path, "lease_store_path")
            if lease_store_path is not None
            else (self.pool_root / "worktree_shard_leases.json")
        )

    def allocate_slot(self, slot_key: str, *, slug: str | None = None) -> ShardAllocation:
        """Deterministically map *slot_key* onto a shard worktree & object-pool path."""
        clean_key = _validate_non_empty_text(slot_key, "slot_key")
        _reject_forbidden_text(clean_key, "slot_key")
        shard_id, shard_digest = compute_shard_bucket(clean_key, self.shard_count)
        rel_slug = (
            validate_relative_path(slug)
            if slug is not None
            else _sanitize_slug(clean_key)
        )
        wt_candidate = self.pool_root / "worktrees" / shard_id / rel_slug
        pool_candidate = self.pool_root / "object_pools" / shard_id
        wt_path = _ensure_within_root(self.pool_root, wt_candidate, "worktree_path")
        pool_path = _ensure_within_root(self.pool_root, pool_candidate, "object_pool_path")
        return ShardAllocation(
            slot_key=clean_key,
            shard_id=shard_id,
            shard_digest=shard_digest,
            slug=rel_slug,
            worktree_path=str(wt_path),
            object_pool_path=str(pool_path),
        )

    def _read_lease_store(self) -> dict[str, dict[str, Any]]:
        if not self.lease_store_path.is_file():
            return {}
        data = json.loads(self.lease_store_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("leases"), dict):
            raise TypeError(f"Malformed lease store: {self.lease_store_path}")
        return dict(data["leases"])

    def _write_lease_store(self, leases: dict[str, dict[str, Any]]) -> None:
        payload = {
            "schema_version": _LEASE_SCHEMA_VERSION,
            "shard_count": self.shard_count,
            "leases": leases,
        }
        _atomic_write_json_utf8(self.lease_store_path, payload)

    def acquire_lease(
        self,
        slot_key: str,
        *,
        branch: str = "",
        owner_id: str = "",
        slug: str | None = None,
    ) -> WorktreeLease:
        """Allocate a slot and atomically persist its lease record."""
        allocation = self.allocate_slot(slot_key, slug=slug)
        lease = WorktreeLease(
            slot_key=allocation.slot_key,
            shard_id=allocation.shard_id,
            shard_digest=allocation.shard_digest,
            slug=allocation.slug,
            worktree_path=allocation.worktree_path,
            object_pool_path=allocation.object_pool_path,
            branch=str(branch),
            owner_id=str(owner_id),
            acquired_utc=_utc_now_iso(),
        )
        leases = self._read_lease_store()
        leases[lease.slot_key] = asdict(lease)
        self._write_lease_store(leases)
        return lease

    def release_lease(self, slot_key: str) -> bool:
        """Atomically remove *slot_key* from the lease store if present."""
        clean_key = _validate_non_empty_text(slot_key, "slot_key")
        leases = self._read_lease_store()
        if clean_key not in leases:
            return False
        del leases[clean_key]
        self._write_lease_store(leases)
        return True

    def list_leases(self) -> list[WorktreeLease]:
        """Return all persisted leases sorted by ``slot_key``."""
        leases = self._read_lease_store()
        return [WorktreeLease(**leases[key]) for key in sorted(leases)]

    def plan_cleanup(
        self,
        repo_root: str | Path,
        *,
        slot_key: str,
        force: bool = False,
    ) -> GitCommandPlan:
        """Return a validated ``git worktree remove`` plan for *slot_key*."""
        allocation = self.allocate_slot(slot_key)
        return build_worktree_remove_plan(
            repo_root,
            worktree_path=allocation.worktree_path,
            force=force,
        )

    def plan_prune(
        self,
        repo_root: str | Path,
        *,
        dry_run: bool = False,
    ) -> GitCommandPlan:
        """Return a validated ``git worktree prune`` plan for *repo_root*."""
        return build_worktree_prune_plan(repo_root, dry_run=dry_run)

    def plan_disk_floor_gc(
        self,
        repo_root: str | Path,
        candidates: Any,
        *,
        disk_floor_bytes: int,
        monitor_path: str | Path | None = None,
        disk_usage_fn: Callable[..., Any] | None = None,
        protected_branches: Sequence[str] = (),
        force_remove: bool = False,
    ) -> Any:
        """Delegate disk-floor GC planning to ``worktree_disk_floor_gc``."""
        from fractalpus.scale_ops.worktree_disk_floor_gc import (
            plan_disk_floor_gc as _plan_disk_floor_gc,
        )

        return _plan_disk_floor_gc(
            repo_root,
            candidates,
            disk_floor_bytes=disk_floor_bytes,
            monitor_path=monitor_path,
            disk_usage_fn=disk_usage_fn,
            protected_branches=protected_branches,
            force_remove=force_remove,
        )

    def verify_zero_orphans(self, repo_root: str | Path) -> Any:
        """Delegate zero-orphan worktree verification to ``worktree_disk_floor_gc``."""
        from fractalpus.scale_ops.worktree_disk_floor_gc import (
            verify_zero_orphan_worktrees as _verify_zero_orphan_worktrees,
        )

        return _verify_zero_orphan_worktrees(repo_root)

    def run_disk_floor_gc(
        self,
        repo_root: str | Path,
        candidates: Any,
        *,
        disk_floor_bytes: int,
        monitor_path: str | Path | None = None,
        disk_usage_fn: Callable[..., Any] | None = None,
        run_cmd: Callable[..., Any] | None = None,
        protected_branches: Sequence[str] = (),
        force_remove: bool = False,
        fail_closed_on_insufficient: bool = True,
    ) -> Any:
        """Delegate disk-floor GC execution to ``worktree_disk_floor_gc``."""
        from fractalpus.scale_ops.worktree_disk_floor_gc import (
            execute_disk_floor_gc as _execute_disk_floor_gc,
        )

        return _execute_disk_floor_gc(
            repo_root,
            candidates,
            disk_floor_bytes=disk_floor_bytes,
            monitor_path=monitor_path,
            disk_usage_fn=disk_usage_fn,
            run_cmd=run_cmd,
            shard_manager=self,
            protected_branches=protected_branches,
            force_remove=force_remove,
            fail_closed_on_insufficient=fail_closed_on_insufficient,
        )
