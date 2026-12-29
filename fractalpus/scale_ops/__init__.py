"""Self-healing scale operations for Fractalpus.

Public primitives:
- Git lock recovery: :func:`heal_git_locks`, :func:`find_git_lock_files`,
  :func:`resolve_git_dirs`, :func:`detect_live_git_pids`,
  :class:`LockHealReceipt`, :class:`HealReport`.
- Mechanical conflict autorebase: :func:`resolve_mechanical_conflicts`,
  :func:`resolve_conflict_text`, :func:`is_mechanical_lockfile`,
  :func:`has_conflict_markers`, :data:`MECHANICAL_LOCKFILES`,
  :class:`FileResolution`, :class:`AutorebaseReceipt`.
- Per-provider backoff: :class:`ProviderBackoffManager`,
  :class:`ProviderBackoff`, :class:`BackoffReceipt`,
  :func:`parse_retry_after`, :data:`DEFAULT_PROVIDERS`.
"""

from __future__ import annotations

from fractalpus.scale_ops.git_lock_healer import (
    HealReport,
    LockHealReceipt,
    detect_live_git_pids,
    find_git_lock_files,
    heal_git_locks,
    resolve_git_dirs,
)
from fractalpus.scale_ops.lockfile_autorebase import (
    MECHANICAL_LOCKFILES,
    AutorebaseReceipt,
    FileResolution,
    has_conflict_markers,
    is_mechanical_lockfile,
    resolve_conflict_text,
    resolve_mechanical_conflicts,
)
from fractalpus.scale_ops.provider_backoff import (
    DEFAULT_PROVIDERS,
    BackoffReceipt,
    ProviderBackoff,
    ProviderBackoffManager,
    parse_retry_after,
)

__all__ = [
    "DEFAULT_PROVIDERS",
    "MECHANICAL_LOCKFILES",
    "AutorebaseReceipt",
    "BackoffReceipt",
    "FileResolution",
    "HealReport",
    "LockHealReceipt",
    "ProviderBackoff",
    "ProviderBackoffManager",
    "detect_live_git_pids",
    "find_git_lock_files",
    "has_conflict_markers",
    "heal_git_locks",
    "is_mechanical_lockfile",
    "parse_retry_after",
    "resolve_conflict_text",
    "resolve_git_dirs",
    "resolve_mechanical_conflicts",
]
