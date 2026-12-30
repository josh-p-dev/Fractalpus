"""Fail-closed Git Privacy Rail for the Ghost Hands Local Encrypted Replay Vault.

Rules:
- Default vault root is strictly under gitignored ``.ops/captures/vault/`` and
  key material under ``.ops/captures/.vault_key``.
- Any path inside a git repository or git worktree MUST be:
  1. NOT inside ``.git`` itself,
  2. NOT tracked by git (``git ls-files``), AND
  3. Explicitly ignored by git (``git check-ignore`` returns 0).
- If ``git`` cannot verify ignore/tracking status inside a git repo, fail closed
  with ``PrivacyRailViolationError``.
- Non-repo directories (e.g. isolated temp directories for unit tests or external
  private storage outside git) are allowed when ``allow_non_repo=True``.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

from fractalpus.ghost_hands.replay_vault.errors import PrivacyRailViolationError

_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_TRAVERSAL_SPLIT_RE = re.compile(r"[\\/]+")


def _has_git_marker(directory: Path) -> bool:
    marker = directory / ".git"
    try:
        return marker.exists() or os.path.lexists(marker)
    except OSError:
        return False


def find_enclosing_git_root(path: str | Path) -> Path | None:
    """Return the nearest ancestor containing ``.git`` (dir or worktree file), or None."""
    p = Path(os.path.abspath(str(path)))
    for anc in (p, *p.parents):
        if _has_git_marker(anc):
            return anc
    return None


def _is_unc_or_device_path(raw: str) -> bool:
    if raw.startswith(("\\\\", "//")):
        return True
    upper = raw.upper()
    return upper.startswith(("\\\\?\\", "\\\\.\\"))


def _has_traversal_component(raw: str) -> bool:
    if ".." in _TRAVERSAL_SPLIT_RE.split(raw):
        return True
    try:
        return ".." in Path(raw).parts
    except (ValueError, TypeError):
        return True


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    return bool(file_attrs and (file_attrs & _FILE_ATTRIBUTE_REPARSE_POINT))


def _run_git(repo_root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PrivacyRailViolationError(
            f"Fail-closed privacy rail: unable to invoke git in {repo_root}: {exc}"
        ) from exc


def _validate_inside_git_repo(candidate: Path, repo_root: Path) -> None:
    try:
        rel = candidate.relative_to(repo_root)
    except ValueError as exc:
        raise PrivacyRailViolationError(
            f"Fail-closed privacy rail: cannot resolve relative path {candidate} under {repo_root}"
        ) from exc

    rel_parts = rel.parts
    if not rel_parts:
        raise PrivacyRailViolationError(
            f"Vault path cannot be the git repository root itself: {repo_root}"
        )
    if any(part.lower() == ".git" for part in rel_parts):
        raise PrivacyRailViolationError(
            f"Vault path must never target .git metadata: {candidate}"
        )

    rel_posix = rel.as_posix()

    # 1. Refuse if the path itself or anything under it is tracked by git.
    ls_res = _run_git(repo_root, ["ls-files", "--", rel_posix])
    if ls_res.returncode != 0:
        raise PrivacyRailViolationError(
            f"Fail-closed privacy rail: git ls-files failed for {rel_posix!r}: {ls_res.stderr.strip()}"
        )
    if ls_res.stdout.strip():
        raise PrivacyRailViolationError(
            f"Refused git-tracked path inside repository ({repo_root}): {rel_posix!r}"
        )

    # 2. Require explicit gitignore coverage so vault data can never be accidentally committed.
    ign_res = _run_git(repo_root, ["check-ignore", "-q", "--no-index", "--", rel_posix])
    if ign_res.returncode != 0:
        raise PrivacyRailViolationError(
            f"Refused non-gitignored path inside git repository ({repo_root}): {rel_posix!r}. "
            "Vault and key paths inside a git repo must be gitignored (e.g. .ops/captures/vault/)."
        )


def validate_vault_path(
    path: str | Path,
    *,
    allow_non_repo: bool = True,
) -> Path:
    """Validate that a vault or key path obeys the fail-closed Git Privacy Rail.

    Returns the resolved ``Path`` if safe; raises ``PrivacyRailViolationError`` otherwise.
    """
    if not isinstance(path, (str, Path)):
        raise PrivacyRailViolationError(
            f"Vault path must be str or Path (got {type(path).__name__})"
        )
    raw = str(path)
    if not raw.strip():
        raise PrivacyRailViolationError("Vault path must not be empty or whitespace")
    if "\x00" in raw:
        raise PrivacyRailViolationError("Vault path must not contain NUL bytes")
    if _is_unc_or_device_path(raw):
        raise PrivacyRailViolationError(f"Vault path must not be a UNC or device path: {raw!r}")
    if _has_traversal_component(raw):
        raise PrivacyRailViolationError(f"Vault path must not contain '..' traversal segments: {raw!r}")

    expanded = os.path.expanduser(raw)
    logical = Path(os.path.abspath(expanded))
    resolved = logical.resolve(strict=False)
    real = Path(os.path.realpath(str(logical)))

    # Inspect symlink/junction hops as well as logical/resolved/real forms.
    candidates: list[Path] = []
    seen: set[str] = set()
    for cand in (logical, resolved, real):
        key = os.path.normcase(os.path.normpath(str(cand)))
        if key not in seen:
            seen.add(key)
            candidates.append(cand)

    for comp in (logical, *logical.parents):
        if _is_reparse_or_symlink(comp):
            target = comp.resolve(strict=False)
            key = os.path.normcase(os.path.normpath(str(target)))
            if key not in seen:
                seen.add(key)
                candidates.append(target)

    in_any_repo = False
    for cand in candidates:
        repo_root = find_enclosing_git_root(cand)
        if repo_root is not None:
            in_any_repo = True
            _validate_inside_git_repo(cand, repo_root)

    if not in_any_repo and not allow_non_repo:
        raise PrivacyRailViolationError(
            f"Vault path is outside any git repository and allow_non_repo=False: {resolved}"
        )

    return resolved


def default_vault_dir(base: str | Path | None = None) -> Path:
    """Return the default gitignored vault directory (``.ops/captures/vault``)."""
    root = Path(base).resolve() if base is not None else (find_enclosing_git_root(Path.cwd()) or Path.cwd().resolve())
    return root / ".ops" / "captures" / "vault"


def default_key_path(vault_dir: Path) -> Path:
    """Return the default local key file path adjacent to ``vault_dir``."""
    return vault_dir.parent / ".vault_key"


__all__ = [
    "default_key_path",
    "default_vault_dir",
    "find_enclosing_git_root",
    "validate_vault_path",
]
