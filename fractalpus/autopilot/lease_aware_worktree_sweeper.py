"""Lease-aware stale and locked git worktree sweeper (GM-1 #9139 / Epic #9135).

Parses ``git worktree list --porcelain``, consults active bus/shift/lease state
to protect live leased worktrees, and safely reclaims merged, closed, or
prunable ``pool/*`` and ``sniper/*`` worktrees.

Safety invariants:
- Default ``dry_run=True`` performs zero mutations.
- Never unlocks or removes the main worktree, protected branches, dirty
  worktrees, or worktrees holding an active lease.
- Unlocks locked worktrees whose leases have expired strictly via
  ``git worktree unlock`` before calling ``git worktree remove`` and
  ``git worktree prune``.
- Uses ``fractalpus.fs_atomic.atomic_write_json`` when persisting optional
  receipt files.
- Pure Python 3.10+ stdlib (``datetime.timezone.utc``).
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.scale_ops.branch_and_worktree_gc import (
    WorktreeLeakCandidate,
    is_sniper_or_pool_worktree,
    plan_branch_and_worktree_gc,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_LOG = logging.getLogger(__name__)

_ISO_FRAC_RE = re.compile(r"(\.\d+)(?=(?:[Zz]|[+-]\d{2}:?\d{2})?$)")
_DEFAULT_TARGET_PREFIXES: tuple[str, ...] = ("pool/", "sniper/")
_DEFAULT_PROTECTED_BRANCHES: frozenset[str] = frozenset({"main", "master"})
_RETIRED_LEASE_STATUSES: frozenset[str] = frozenset(
    {"retired", "archived", "completed", "closed", "done", "released", "expired"}
)
_SAFE_EPHEMERAL_FILENAMES: frozenset[str] = frozenset(
    {"DONE.json", "deliverable.md", "SHIFT_HANDOFF.md", "SHIFT_HANDOFF.json"}
)
_SAFE_EPHEMERAL_DIRS: frozenset[str] = frozenset(
    {".ops", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
)
_PATH_KEYS: tuple[str, ...] = (
    "worktree",
    "worktree_path",
    "workspace_root",
    "workspace",
    "cwd",
)
_EXPIRY_KEYS: tuple[str, ...] = (
    "lease_expires_at",
    "expires_at",
    "expiry",
    "expire_at",
)


def _normalize_path(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: Any) -> float | None:
    """Parse an ISO-8601 string or epoch number into UTC epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None

    def _norm_frac(match: re.Match[str]) -> str:
        digits = match.group(1)[1:]
        return "." + (digits[:6] if len(digits) > 6 else digits.ljust(6, "0"))

    normalized = _ISO_FRAC_RE.sub(_norm_frac, text)
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _is_safe_ephemeral_path(rel_path: str) -> bool:
    cleaned = rel_path.strip().strip('"').replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip("/")
    if not cleaned:
        return False
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p == ".." for p in parts):
        return False
    if len(parts) == 1 and parts[0] in _SAFE_EPHEMERAL_FILENAMES:
        return True
    if parts[0] == ".ops":
        return True
    return any(part in _SAFE_EPHEMERAL_DIRS for part in parts)


def _classify_status_porcelain(status_output: str) -> str:
    """Return ``clean``, ``ephemeral_only``, or ``dirty``."""
    lines = [
        line for line in (raw.rstrip("\r\n") for raw in status_output.splitlines()) if line
    ]
    if not lines:
        return "clean"
    for line in lines:
        if len(line) < 4 or line[:2] != "??":
            return "dirty"
        if not _is_safe_ephemeral_path(line[3:]):
            return "dirty"
    return "ephemeral_only"


@dataclass
class PorcelainWorktree:
    """Structured record parsed from ``git worktree list --porcelain``."""

    path: str
    head: str = ""
    branch: str = ""
    is_detached: bool = False
    is_locked: bool = False
    lock_reason: str | None = None
    is_prunable: bool = False
    prunable_reason: str | None = None
    is_main: bool = False
    exists: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LeaseStateSnapshot:
    """Aggregated active and expired lease state across bus/shift/lease dirs."""

    active_paths: set[str] = field(default_factory=set)
    active_branches: set[str] = field(default_factory=set)
    expired_paths: set[str] = field(default_factory=set)
    expired_branches: set[str] = field(default_factory=set)
    sources_scanned: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def has_active_lease(self, wt_path: str, branch: str) -> bool:
        if _normalize_path(wt_path) in self.active_paths:
            return True
        norm_branch = branch.strip().removeprefix("refs/heads/")
        return bool(norm_branch and norm_branch in self.active_branches)

    def has_expired_lease(self, wt_path: str, branch: str) -> bool:
        if self.has_active_lease(wt_path, branch):
            return False
        if _normalize_path(wt_path) in self.expired_paths:
            return True
        norm_branch = branch.strip().removeprefix("refs/heads/")
        return bool(norm_branch and norm_branch in self.expired_branches)


@dataclass
class SweepCandidate:
    """Evaluation outcome for a single worktree inspected by the sweeper."""

    path: str
    branch: str
    head: str
    is_locked: bool
    is_prunable: bool
    is_merged: bool
    lease_status: str  # "active" | "expired" | "none"
    action: str  # "skip" | "unlock_and_remove" | "remove" | "unlock_and_prune" | "prune"
    reason: str
    ephemeral_only_dirty: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LeaseAwareSweepReceipt:
    """Structured receipt returned by :func:`sweep_stale_and_locked_worktrees`."""

    repo_root: str
    base_ref: str
    dry_run: bool
    timestamp: str = field(default_factory=_utc_now_iso)
    total_worktrees: int = 0
    unlocked_worktrees: list[str] = field(default_factory=list)
    removed_worktrees: list[str] = field(default_factory=list)
    deleted_branches: list[str] = field(default_factory=list)
    pruned_metadata: bool = False
    planned_actions: list[dict[str, Any]] = field(default_factory=list)
    skipped_worktrees: dict[str, str] = field(default_factory=dict)
    sources_scanned: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "base_ref": self.base_ref,
            "dry_run": self.dry_run,
            "timestamp": self.timestamp,
            "total_worktrees": self.total_worktrees,
            "unlocked_worktrees": list(self.unlocked_worktrees),
            "removed_worktrees": list(self.removed_worktrees),
            "deleted_branches": list(self.deleted_branches),
            "pruned_metadata": self.pruned_metadata,
            "planned_actions": list(self.planned_actions),
            "skipped_worktrees": dict(self.skipped_worktrees),
            "sources_scanned": list(self.sources_scanned),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
        }


def parse_worktree_porcelain(porcelain_output: str) -> list[PorcelainWorktree]:
    """Parse ``git worktree list --porcelain`` output into structured records."""
    records: list[PorcelainWorktree] = []
    current: dict[str, Any] = {}

    def _flush(entry: dict[str, Any]) -> None:
        wt_path = str(entry.get("path") or "").strip()
        if not wt_path:
            return
        records.append(
            PorcelainWorktree(
                path=wt_path,
                head=str(entry.get("head") or ""),
                branch=str(entry.get("branch") or ""),
                is_detached=bool(entry.get("is_detached", False)),
                is_locked=bool(entry.get("is_locked", False)),
                lock_reason=entry.get("lock_reason"),
                is_prunable=bool(entry.get("is_prunable", False)),
                prunable_reason=entry.get("prunable_reason"),
                is_main=len(records) == 0,
                exists=Path(wt_path).exists(),
            )
        )

    for raw_line in porcelain_output.splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                _flush(current)
                current = {}
            continue
        if line.startswith("worktree "):
            if current:
                _flush(current)
                current = {}
            current["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            current["branch"] = ref.removeprefix("refs/heads/")
            current["is_detached"] = False
        elif line == "detached":
            current["branch"] = ""
            current["is_detached"] = True
        elif line == "locked":
            current["is_locked"] = True
            current["lock_reason"] = None
        elif line.startswith("locked "):
            current["is_locked"] = True
            current["lock_reason"] = line[len("locked ") :].strip() or None
        elif line == "prunable":
            current["is_prunable"] = True
            current["prunable_reason"] = None
        elif line.startswith("prunable "):
            current["is_prunable"] = True
            current["prunable_reason"] = line[len("prunable ") :].strip() or None

    if current:
        _flush(current)
    return records


def _iter_lease_json_files(directory: Path) -> list[tuple[Path, bool]]:
    """Return ``(json_path, in_archive)`` pairs beneath *directory*."""
    if not directory.is_dir():
        return []
    found: list[tuple[Path, bool]] = []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return found

    for entry in entries:
        if entry.name == "archive" and entry.is_dir():
            try:
                for arch in entry.iterdir():
                    if arch.is_file() and arch.suffix == ".json":
                        found.append((arch, True))
                    elif arch.is_dir():
                        for name in ("card.json", "pcp_card.json", "lease.json"):
                            cand = arch / name
                            if cand.is_file():
                                found.append((cand, True))
                                break
            except OSError:
                continue
        elif entry.name == "active" and entry.is_dir():
            try:
                for act in entry.iterdir():
                    if act.is_file() and act.suffix == ".json":
                        found.append((act, False))
            except OSError:
                continue
        elif entry.is_file() and entry.suffix == ".json":
            found.append((entry, False))
        elif entry.is_dir():
            for name in ("card.json", "pcp_card.json", "lease.json"):
                cand = entry / name
                if cand.is_file():
                    found.append((cand, False))
                    break
    return found


def _extract_lease_refs(
    data: Mapping[str, Any],
    worktrees_root: Path,
) -> tuple[set[str], set[str]]:
    paths: set[str] = set()
    branches: set[str] = set()
    for key in _PATH_KEYS:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            paths.add(_normalize_path(val.strip()))
    slot = data.get("slot")
    if isinstance(slot, str) and slot.strip():
        paths.add(_normalize_path(worktrees_root / slot.strip()))
    branch = data.get("branch")
    if isinstance(branch, str) and branch.strip():
        branches.add(branch.strip().removeprefix("refs/heads/"))
    return paths, branches


def _classify_lease_expiry(
    data: Mapping[str, Any],
    *,
    in_archive: bool,
    now_ts: float,
) -> bool:
    """Return True if *data* represents an expired/retired lease."""
    if in_archive or data.get("retired") is True or data.get("active") is False:
        return True
    status = str(data.get("status") or "").strip().lower()
    if status in _RETIRED_LEASE_STATUSES:
        return True
    for key in _EXPIRY_KEYS:
        exp_ts = _parse_timestamp(data.get(key))
        if exp_ts is not None:
            return exp_ts <= now_ts
    ttl_raw = data.get("ttl_seconds")
    if isinstance(ttl_raw, (int, float)) and not isinstance(ttl_raw, bool):
        anchor_ts = (
            _parse_timestamp(data.get("heartbeat_at"))
            or _parse_timestamp(data.get("renewed_at"))
            or _parse_timestamp(data.get("updated_at"))
            or _parse_timestamp(data.get("acquired_at"))
            or _parse_timestamp(data.get("created_at"))
        )
        if anchor_ts is not None:
            return (anchor_ts + float(ttl_raw)) <= now_ts
    return False


def collect_lease_state(
    repo_root: str | Path,
    *,
    bus_dirs: Iterable[str | Path] = (),
    now_ts: float | None = None,
) -> LeaseStateSnapshot:
    """Collect active and expired lease state from bus, shift, and lease dirs.

    Missing directories or files are handled gracefully with no error and zero
    invented ceilings. Active leases always take precedence over expired leases.
    """
    root = Path(repo_root).resolve()
    worktrees_root = root / ".worktrees"
    effective_now = time.time() if now_ts is None else float(now_ts)
    snapshot = LeaseStateSnapshot()

    candidates: list[Path] = [Path(p).expanduser() for p in bus_dirs]
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        ops_base = Path(env_ops).expanduser()
        candidates.extend(
            [
                ops_base / "bus",
                ops_base / "shifts",
                ops_base / "leases",
                ops_base / "worktree_leases",
                ops_base / "cos_pr_leases",
            ]
        )
    repo_ops = root / ".ops"
    candidates.extend(
        [
            repo_ops / "bus",
            repo_ops / "shifts",
            repo_ops / "leases",
            repo_ops / "worktree_leases",
            repo_ops / "cos_pr_leases",
        ]
    )

    seen_dirs: set[str] = set()
    for cdir in candidates:
        norm_dir = _normalize_path(cdir)
        if norm_dir in seen_dirs:
            continue
        seen_dirs.add(norm_dir)
        if not cdir.is_dir():
            continue
        snapshot.sources_scanned.append(str(cdir))
        for json_path, in_archive in _iter_lease_json_files(cdir):
            try:
                raw = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError, TypeError) as exc:
                _LOG.debug("Skipping unreadable lease file %s: %s", json_path, exc)
                snapshot.warnings.append(f"unreadable_lease:{json_path.name}")
                continue
            if not isinstance(raw, Mapping):
                continue
            paths, branches = _extract_lease_refs(raw, worktrees_root)
            if not paths and not branches:
                continue
            is_expired = _classify_lease_expiry(
                raw,
                in_archive=in_archive,
                now_ts=effective_now,
            )
            if is_expired:
                snapshot.expired_paths.update(paths)
                snapshot.expired_branches.update(branches)
            else:
                snapshot.active_paths.update(paths)
                snapshot.active_branches.update(branches)

    snapshot.expired_paths -= snapshot.active_paths
    snapshot.expired_branches -= snapshot.active_branches
    return snapshot


def _is_target_pool_or_sniper(
    wt: PorcelainWorktree,
    target_prefixes: tuple[str, ...],
) -> bool:
    return is_sniper_or_pool_worktree(wt.path, wt.branch, target_prefixes=target_prefixes)


def _run_git(
    repo_root: Path,
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    cmd = ["git", *args]
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd or repo_root),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"git timed out after {timeout}s")
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 127, "", f"git execution failed: {exc}")


def _is_merged(repo_root: Path, head: str, base_ref: str) -> bool:
    if not head:
        return False
    proc = _run_git(repo_root, ["merge-base", "--is-ancestor", head, base_ref])
    if proc.returncode == 0:
        return True
    cherry = _run_git(repo_root, ["cherry", base_ref, head])
    if cherry.returncode == 0:
        lines = [ln.strip() for ln in cherry.stdout.splitlines() if ln.strip()]
        if lines and all(ln.startswith("-") for ln in lines):
            return True
    return False


def _classify_wt_dirty(repo_root: Path, wt_path: Path) -> str:
    if not wt_path.exists():
        return "clean"
    proc = _run_git(repo_root, ["status", "--porcelain"], cwd=wt_path)
    if proc.returncode != 0:
        return "dirty"
    return _classify_status_porcelain(proc.stdout)


def sweep_stale_and_locked_worktrees(
    repo_root: str | Path,
    *,
    base_ref: str = "HEAD",
    dry_run: bool = True,
    bus_dirs: Iterable[str | Path] = (),
    target_prefixes: tuple[str, ...] = _DEFAULT_TARGET_PREFIXES,
    protected_branches: Iterable[str] = _DEFAULT_PROTECTED_BRANCHES,
    unlock_unleased_locked: bool = False,
    prune_merged_branches: bool = True,
    now_ts: float | None = None,
    receipt_path: str | Path | None = None,
) -> LeaseAwareSweepReceipt:
    """Safely discover and sweep stale/merged/locked ``pool/*`` and ``sniper/*`` worktrees.

    Defaults to ``dry_run=True`` so callers receive a full plan with zero
    mutations unless execution is explicitly requested.
    """
    root = Path(repo_root).resolve()
    protected = frozenset(str(b).strip().removeprefix("refs/heads/") for b in protected_branches if str(b).strip())
    receipt = LeaseAwareSweepReceipt(repo_root=str(root), base_ref=base_ref, dry_run=dry_run)

    wt_proc = _run_git(root, ["worktree", "list", "--porcelain"])
    if wt_proc.returncode != 0:
        detail = (wt_proc.stderr or wt_proc.stdout or f"exit {wt_proc.returncode}").strip()
        receipt.errors.append(f"worktree list failed: {detail}")
        return receipt

    worktrees = parse_worktree_porcelain(wt_proc.stdout)
    receipt.total_worktrees = len(worktrees)

    leases = collect_lease_state(root, bus_dirs=bus_dirs, now_ts=now_ts)
    receipt.sources_scanned = list(leases.sources_scanned)
    receipt.warnings.extend(leases.warnings)

    candidates: list[SweepCandidate] = []
    has_prunable = False

    for wt in worktrees:
        if wt.is_prunable or not wt.exists:
            has_prunable = True

        if wt.is_main:
            receipt.skipped_worktrees[wt.path] = "main_worktree"
            continue
        if wt.branch and wt.branch in protected:
            receipt.skipped_worktrees[wt.path] = f"protected_branch:{wt.branch}"
            continue

        has_active = leases.has_active_lease(wt.path, wt.branch)
        has_expired = leases.has_expired_lease(wt.path, wt.branch)
        lease_status = "active" if has_active else ("expired" if has_expired else "none")

        if has_active:
            receipt.skipped_worktrees[wt.path] = "active_lease"
            continue

        if not _is_target_pool_or_sniper(wt, target_prefixes):
            receipt.skipped_worktrees[wt.path] = "non_target_branch"
            continue

        if wt.is_locked and not has_expired and not unlock_unleased_locked:
            receipt.skipped_worktrees[wt.path] = "locked_without_expired_lease"
            continue

        if not wt.exists or wt.is_prunable:
            action = "unlock_and_prune" if wt.is_locked else "prune"
            candidates.append(
                SweepCandidate(
                    path=wt.path,
                    branch=wt.branch,
                    head=wt.head,
                    is_locked=wt.is_locked,
                    is_prunable=True,
                    is_merged=False,
                    lease_status=lease_status,
                    action=action,
                    reason="expired_lease_prunable" if has_expired else "prunable_metadata",
                )
            )
            continue

        dirty_state = _classify_wt_dirty(root, Path(wt.path))
        if dirty_state == "dirty":
            receipt.skipped_worktrees[wt.path] = "dirty_worktree"
            continue
        ephemeral_only = dirty_state == "ephemeral_only"

        merged = _is_merged(root, wt.head, base_ref)
        if not merged:
            receipt.skipped_worktrees[wt.path] = "unmerged_worktree"
            continue

        action = "unlock_and_remove" if wt.is_locked else "remove"
        reason = (
            "expired_lease_locked_merged"
            if (wt.is_locked and has_expired)
            else ("locked_merged" if wt.is_locked else "stale_merged")
        )
        candidates.append(
            SweepCandidate(
                path=wt.path,
                branch=wt.branch,
                head=wt.head,
                is_locked=wt.is_locked,
                is_prunable=False,
                is_merged=True,
                lease_status=lease_status,
                action=action,
                reason=reason,
                ephemeral_only_dirty=ephemeral_only,
            )
        )

    receipt.planned_actions = [c.to_dict() for c in candidates]

    if not dry_run:
        need_prune = has_prunable
        removed_branch_candidates: list[WorktreeLeakCandidate] = []
        for cand in candidates:
            if cand.is_locked:
                unlock_proc = _run_git(root, ["worktree", "unlock", cand.path])
                if unlock_proc.returncode != 0:
                    detail = (
                        unlock_proc.stderr or unlock_proc.stdout or f"exit {unlock_proc.returncode}"
                    ).strip()
                    receipt.errors.append(f"unlock failed for {cand.path}: {detail}")
                    receipt.skipped_worktrees[cand.path] = "unlock_failed"
                    continue
                receipt.unlocked_worktrees.append(cand.path)

            if cand.action in {"remove", "unlock_and_remove"}:
                rm_args = (
                    ["worktree", "remove", "--force", cand.path]
                    if cand.ephemeral_only_dirty
                    else ["worktree", "remove", cand.path]
                )
                rm_proc = _run_git(root, rm_args)
                if rm_proc.returncode == 0:
                    receipt.removed_worktrees.append(cand.path)
                    need_prune = True
                    if cand.branch and cand.is_merged:
                        removed_branch_candidates.append(
                            WorktreeLeakCandidate(
                                branch=cand.branch,
                                path=cand.path,
                                is_merged=True,
                                is_dirty=False,
                                is_active=False,
                                is_detached=False,
                                is_retired=cand.lease_status == "expired",
                            )
                        )
                else:
                    detail = (
                        rm_proc.stderr or rm_proc.stdout or f"exit {rm_proc.returncode}"
                    ).strip()
                    receipt.errors.append(f"remove failed for {cand.path}: {detail}")
                    receipt.skipped_worktrees[cand.path] = "remove_failed"
            elif cand.action in {"prune", "unlock_and_prune"}:
                need_prune = True

        if need_prune:
            prune_proc = _run_git(root, ["worktree", "prune"])
            if prune_proc.returncode == 0:
                receipt.pruned_metadata = True
            else:
                detail = (
                    prune_proc.stderr or prune_proc.stdout or f"exit {prune_proc.returncode}"
                ).strip()
                receipt.errors.append(f"prune failed: {detail}")

        if prune_merged_branches and removed_branch_candidates:
            gc_plan = plan_branch_and_worktree_gc(
                removed_branch_candidates,
                protected_branches=protected,
            )
            for cmd in gc_plan.delete_branch_commands:
                branch_name = cmd[-1]
                br_proc = _run_git(root, cmd[1:])
                if br_proc.returncode == 0:
                    receipt.deleted_branches.append(branch_name)
                else:
                    detail = (
                        br_proc.stderr or br_proc.stdout or f"exit {br_proc.returncode}"
                    ).strip()
                    receipt.warnings.append(f"branch_delete_skipped:{branch_name}:{detail}")

        if receipt_path is not None:
            try:
                atomic_write_json(Path(receipt_path), receipt.to_dict())
            except OSError as exc:
                receipt.warnings.append(f"receipt_write_failed:{exc}")

    return receipt


__all__ = [
    "LeaseAwareSweepReceipt",
    "LeaseStateSnapshot",
    "PorcelainWorktree",
    "SweepCandidate",
    "collect_lease_state",
    "parse_worktree_porcelain",
    "sweep_stale_and_locked_worktrees",
]
