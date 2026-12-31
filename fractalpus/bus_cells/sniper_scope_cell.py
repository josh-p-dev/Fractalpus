"""Live bus cell wrapper for sniper-file allowlist & worktree path normalization.

Delegates to :mod:`fractalpus.bus_cells.native_sniper_scope_bridge` so callers
automatically benefit from the native Pure-Blood S0 binary when built, with
honest pure-stdlib Python fallback otherwise.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.bus_cells import native_sniper_scope_bridge


def validate_sniper_paths(
    paths: list[str],
    allowlist: list[str],
    *,
    denylist: list[str] | None = None,
    worktree_root: str = "",
    binary_path: str | Path | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Validate candidate sniper target paths against allowlist and sensitive rules."""
    return native_sniper_scope_bridge.check_scope(
        paths,
        allowlist,
        denylist=denylist,
        worktree_root=worktree_root,
        binary_path=binary_path,
        prefer_native=prefer_native,
    )


def normalize_sniper_path(
    path: str,
    *,
    worktree_root: str = "",
    binary_path: str | Path | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Normalize a single sniper path into worktree-relative POSIX form."""
    return native_sniper_scope_bridge.normalize_path(
        path,
        worktree_root=worktree_root,
        binary_path=binary_path,
        prefer_native=prefer_native,
    )
