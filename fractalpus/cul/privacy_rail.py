"""Canonical fail-closed Hard Privacy Rail for private captures and output dirs.

Ensures real desktop/browser captures, screenshots, videos, and private
verification artifacts remain strictly outside every git repository and git
worktree (including ``.git`` gitdir files, symlinks, Windows junctions, and
reparse points).
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

__all__ = [
    "PrivatePathViolationError",
    "is_inside_git_repo_or_worktree",
    "validate_private_output_dir",
    "validate_private_capture_path",
]

_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_TRAVERSAL_SPLIT_RE = re.compile(r"[\\/]+")
_CUL_CAPTURE_SUBSTRING = ".cul-capture."


class PrivatePathViolationError(ValueError):
    """Raised when a capture or private output path violates the Hard Privacy Rail."""


def _normalize_for_compare(path: Path) -> Path:
    return Path(os.path.normcase(os.path.normpath(str(path))))


def _is_same_or_relative(cand: Path, base: Path) -> bool:
    c = _normalize_for_compare(cand)
    b = _normalize_for_compare(base)
    try:
        c.relative_to(b)
        return True
    except ValueError:
        return False


def _find_package_repo_root() -> Path | None:
    cur = Path(__file__).resolve()
    for anc in (cur, *cur.parents):
        if _has_git_marker(anc):
            return anc
    return None


def _has_git_marker(directory: Path) -> bool:
    """Return True if ``directory/.git`` exists (directory, worktree file, or symlink)."""
    marker = directory / ".git"
    try:
        if marker.exists() or os.path.lexists(marker):
            return True
    except OSError:
        return False
    return False


def _is_unc_or_device_path(raw: str) -> bool:
    """Reject UNC and Windows device namespace paths."""
    if raw.startswith("\\\\") or raw.startswith("//"):
        return True
    upper = raw.upper()
    if upper.startswith("\\\\?\\") or upper.startswith("\\\\.\\"):
        return True
    return False


def _has_traversal_component(raw: str) -> bool:
    """Return True if raw input contains any ``..`` path traversal segment."""
    if ".." in _TRAVERSAL_SPLIT_RE.split(raw):
        return True
    try:
        if ".." in Path(raw).parts:
            return True
    except Exception:
        return True
    return False


def _is_strictly_absolute(raw_path: str) -> bool:
    """Return True only for unambiguous absolute local filesystem paths."""
    if os.name == "nt":
        return bool(_DRIVE_ABS_RE.match(raw_path))
    return os.path.isabs(raw_path)


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True if ``path`` is a POSIX/Windows symlink or NTFS reparse point/junction."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    if file_attrs and (file_attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
        return True
    return False


def _is_cul_capture_name(raw: str) -> bool:
    """Return True if the path basename matches ``*.cul-capture.*``."""
    name = Path(raw).name.lower()
    return _CUL_CAPTURE_SUBSTRING in name


def _candidate_forms(path: str | Path) -> tuple[Path, Path, Path]:
    p = Path(path)
    logical = Path(os.path.abspath(str(p)))
    resolved = p.resolve(strict=False)
    real = Path(os.path.realpath(str(p)))
    return logical, resolved, real


def is_inside_git_repo_or_worktree(path: str | Path) -> bool:
    """Return True if ``path`` (logical or resolved) lies inside any git repo or worktree.

    Walks every ancestor directory checking for ``.git`` (both ``.git`` directories
    and ``.git`` gitdir files used by git worktrees).
    """
    if not isinstance(path, (str, Path)):
        return False
    raw = str(path)
    if not raw.strip() or "\x00" in raw:
        return False

    try:
        expanded = os.path.expanduser(raw)
        logical, resolved, real = _candidate_forms(expanded)
    except (OSError, ValueError):
        return False

    seen: set[str] = set()
    for candidate in (logical, resolved, real):
        for anc in (candidate, *candidate.parents):
            key = os.path.normcase(os.path.normpath(str(anc)))
            if key in seen:
                continue
            seen.add(key)
            if _has_git_marker(anc):
                return True
    return False


def _collect_forbidden_roots(repo_root: str | Path | None) -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        key = os.path.normcase(os.path.normpath(str(p)))
        if key not in seen:
            seen.add(key)
            roots.append(p)

    if repo_root is not None:
        rr_raw = str(repo_root)
        if rr_raw.strip() and "\x00" not in rr_raw:
            rr_exp = os.path.expanduser(rr_raw)
            for form in _candidate_forms(rr_exp):
                _add(form)

    pkg_root = _find_package_repo_root()
    if pkg_root is not None:
        for form in _candidate_forms(pkg_root):
            _add(form)

    return roots


def _check_reparse_components(
    logical: Path,
    forbidden_roots: list[Path],
    *,
    is_capture: bool,
) -> None:
    label = "Capture path" if is_capture else "Private output dir"
    for comp in (logical, *logical.parents):
        if not _is_reparse_or_symlink(comp):
            continue
        target_resolved = comp.resolve(strict=False)
        target_real = Path(os.path.realpath(str(comp)))
        for target in (target_resolved, target_real):
            for base in forbidden_roots:
                if _is_same_or_relative(target, base):
                    raise PrivatePathViolationError(
                        f"{label} traverses symlink/junction into forbidden repo root ({base}): "
                        f"{comp} -> {target}"
                    )
            if is_inside_git_repo_or_worktree(target):
                raise PrivatePathViolationError(
                    f"{label} traverses symlink/junction into a git repository or worktree: "
                    f"{comp} -> {target}"
                )


def _validate_private_path(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
    create: bool = False,
    is_capture: bool = False,
) -> Path:
    label = "Capture path" if is_capture else "Private output dir"
    if not isinstance(path, (str, Path)):
        raise PrivatePathViolationError(
            f"{label} must be a str or Path (got {type(path).__name__})"
        )

    raw = str(path)
    if not raw.strip():
        raise PrivatePathViolationError(f"{label} must not be empty or whitespace")
    if "\x00" in raw:
        raise PrivatePathViolationError(f"{label} must not contain NUL bytes")
    if _is_unc_or_device_path(raw):
        raise PrivatePathViolationError(f"{label} must not be a UNC or device path: {raw!r}")
    if _has_traversal_component(raw):
        raise PrivatePathViolationError(f"{label} must not contain '..' traversal segments: {raw!r}")

    expanded = os.path.expanduser(raw)
    if "\x00" in expanded:
        raise PrivatePathViolationError(f"{label} must not contain NUL bytes")
    if _is_unc_or_device_path(expanded):
        raise PrivatePathViolationError(f"{label} must not be a UNC or device path: {expanded!r}")
    if _has_traversal_component(expanded):
        raise PrivatePathViolationError(f"{label} must not contain '..' traversal segments: {expanded!r}")
    if not _is_strictly_absolute(expanded):
        raise PrivatePathViolationError(f"{label} must be an absolute local path: {raw!r}")

    logical, resolved, real = _candidate_forms(expanded)
    forbidden_roots = _collect_forbidden_roots(repo_root)
    cul_capture = _is_cul_capture_name(expanded)

    _check_reparse_components(logical, forbidden_roots, is_capture=is_capture)

    for candidate in (logical, resolved, real):
        for base in forbidden_roots:
            if _is_same_or_relative(candidate, base):
                if cul_capture:
                    raise PrivatePathViolationError(
                        f"*.cul-capture.* files are strictly forbidden inside repo_root ({base}): {candidate}"
                    )
                raise PrivatePathViolationError(
                    f"{label} must not be inside repo_root ({base}): {candidate}"
                )
        if is_inside_git_repo_or_worktree(candidate):
            if cul_capture:
                raise PrivatePathViolationError(
                    f"*.cul-capture.* files are strictly forbidden inside a git repository or worktree: {candidate}"
                )
            raise PrivatePathViolationError(
                f"{label} must not be inside a git repository or worktree: {candidate}"
            )

    if create:
        resolved.mkdir(parents=True, exist_ok=True)

    return resolved


def validate_private_output_dir(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
    create: bool = False,
) -> Path:
    """Validate that a private output directory is strictly outside all git repos/worktrees."""
    return _validate_private_path(
        path,
        repo_root=repo_root,
        create=create,
        is_capture=False,
    )


def validate_private_capture_path(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> Path:
    """Validate that a capture file path (including ``*.cul-capture.*``) stays outside git."""
    resolved = _validate_private_path(
        path,
        repo_root=repo_root,
        create=False,
        is_capture=True,
    )
    # Double-check parent directory containment explicitly as well.
    _validate_private_path(
        resolved.parent,
        repo_root=repo_root,
        create=False,
        is_capture=False,
    )
    return resolved
