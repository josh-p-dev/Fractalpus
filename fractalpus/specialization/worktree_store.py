"""Linked git worktree redirection for shared `.ops` specialization stores (L1)."""

from __future__ import annotations

from pathlib import Path


def detect_repo_root_from_store_dir(store_dir: Path | str) -> Path | None:
    """Return the parent of ``.ops`` if ``store_dir`` is under ``<repo>/.ops/...``."""
    resolved = Path(store_dir).resolve()
    for candidate in (resolved, *resolved.parents):
        if candidate.name == ".ops":
            return candidate.parent
    return None


def resolve_shared_specialization_dir(
    store_dir: Path | str,
    *,
    resolve_worktree: bool = True,
) -> Path:
    """Map a linked worktree's ``.ops/...`` store path to the main repository root.

    Non-git directories (e.g. ``tmp_path`` test dirs), main repository paths
    (where ``.git`` is a directory), and paths outside ``.ops/`` are returned unchanged.
    """
    original = Path(store_dir)
    if not resolve_worktree:
        return original

    resolved = original.resolve()
    for wt_root in (resolved, *resolved.parents):
        git_marker = wt_root / ".git"
        if git_marker.is_dir():
            # Inside a main repository, never redirect.
            return original
        if not git_marker.is_file():
            continue

        try:
            rel = resolved.relative_to(wt_root)
        except ValueError:
            return original
        if not rel.parts or rel.parts[0] != ".ops":
            # Path is outside `.ops/` in the linked worktree; never redirect.
            return original

        try:
            marker_text = git_marker.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return original
        if not marker_text.startswith("gitdir:"):
            return original

        raw_gitdir = marker_text.split(":", 1)[1].strip()
        if not raw_gitdir:
            return original
        gitdir_path = Path(raw_gitdir)
        if not gitdir_path.is_absolute():
            gitdir_path = (wt_root / gitdir_path).resolve()
        else:
            gitdir_path = gitdir_path.resolve()

        commondir_file = gitdir_path / "commondir"
        if not commondir_file.is_file():
            return original
        try:
            raw_commondir = commondir_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return original
        if not raw_commondir:
            return original

        common_git_dir = Path(raw_commondir)
        if not common_git_dir.is_absolute():
            common_git_dir = (gitdir_path / common_git_dir).resolve()
        else:
            common_git_dir = common_git_dir.resolve()

        main_repo_root = common_git_dir.parent
        if main_repo_root == wt_root:
            return original
        return main_repo_root / rel

    return original
