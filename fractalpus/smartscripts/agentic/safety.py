"""Repo-jail path safety, secret-path guards, and safe directory walking.

Shared by ``fractalpus.smartscripts.agentic.toolsets``,
``fractalpus.smartscripts.agentic.engine``, and ``fractalpus.doctrine.gate``.
"""

from __future__ import annotations

import fnmatch
import os
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

__all__ = [
    "FORBIDDEN_BASENAMES",
    "FORBIDDEN_EXTENSIONS",
    "FORBIDDEN_PATH_PARTS",
    "SEARCH_EXCLUDE_DIRS",
    "is_forbidden_path",
    "resolve_safe_path",
]

SEARCH_EXCLUDE_DIRS: frozenset[str] = frozenset({
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
})

FORBIDDEN_PATH_PARTS: frozenset[str] = frozenset({
    ".ops/captures",
    "credentials",
})

FORBIDDEN_EXTENSIONS: frozenset[str] = frozenset({
    ".pem",
    ".key",
    ".p12",
    ".pfx",
})

FORBIDDEN_BASENAMES: frozenset[str] = frozenset({
    "secrets.json",
    "id_rsa",
    "id_ed25519",
    "credentials",
    "credentials.json",
})


def is_forbidden_path(rel_posix: str, *, for_write: bool = False) -> bool:
    """Return True if a normalized relative POSIX path hits a forbidden secret/safety rail."""
    if not isinstance(rel_posix, str) or "\x00" in rel_posix:
        return True
    cleaned = rel_posix.replace("\\", "/").strip("/")
    if not cleaned:
        return False
    lowered = cleaned.lower()
    parts = [p for p in lowered.split("/") if p]
    if not parts:
        return False
    if ".." in parts:
        return True

    if (
        lowered == ".ops/captures"
        or lowered.startswith(".ops/captures/")
        or "/.ops/captures/" in f"/{lowered}/"
    ):
        return True
    if "credentials" in parts or ".aws" in parts or ".ssh" in parts:
        return True
    if for_write and ".git" in parts:
        return True

    for idx in range(len(parts) - 1):
        if parts[idx] == ".git" and parts[idx + 1] == "config":
            return True
        if parts[idx] in {".ops", ".fractalpus"} and parts[idx + 1].startswith("secrets"):
            return True

    basename = parts[-1]
    if basename.startswith((".env", "secrets", "credentials")):
        return True
    if basename in FORBIDDEN_BASENAMES or basename.startswith("id_rsa"):
        return True
    for ext in FORBIDDEN_EXTENSIONS:
        if basename.endswith(ext):
            return True
    return False


def resolve_safe_path(
    repo_root: Path | str,
    raw_path: str,
    *,
    for_write: bool = False,
) -> tuple[Path, str]:
    """Resolve ``raw_path`` inside ``repo_root`` and reject escapes or forbidden paths."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("invalid_path: path must be a non-empty string")
    if "\x00" in raw_path:
        raise ValueError("invalid_path: null byte in path")
    if isinstance(repo_root, str) and (not repo_root.strip() or "\x00" in repo_root):
        raise ValueError("invalid_path: repo_root must be a non-empty string without null bytes")

    root = Path(repo_root).resolve()
    candidate = Path(raw_path.replace("\\", "/"))
    full_candidate = candidate if candidate.is_absolute() else (root / candidate)

    # Check lexical relative form first to catch forbidden names even when absent.
    try:
        lexical_rel = full_candidate.resolve(strict=False).relative_to(root).as_posix()
    except ValueError as exc:
        raise ValueError(f"path_escape: {raw_path!r} escapes repo_root") from exc
    if is_forbidden_path(lexical_rel, for_write=for_write):
        raise ValueError(f"forbidden_path: access to {lexical_rel!r} is blocked")

    resolved = full_candidate.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"path_escape: {raw_path!r} escapes repo_root")

    rel_posix = resolved.relative_to(root).as_posix()
    if is_forbidden_path(rel_posix, for_write=for_write):
        raise ValueError(f"forbidden_path: access to {rel_posix!r} is blocked")
    return resolved, rel_posix


def _normalize_allowed_patterns(
    repo_root: Path,
    allowed_paths: Sequence[str] | None,
) -> tuple[str, ...]:
    if not allowed_paths:
        return ()
    root = repo_root.resolve()
    normalized: list[str] = []
    for raw in allowed_paths:
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
            continue
        cleaned = raw.strip().replace("\\", "/")
        has_glob = any(ch in cleaned for ch in ("*", "?", "["))
        if has_glob:
            cleaned = cleaned.removeprefix("./")
            if (
                cleaned.startswith("/")
                or ".." in cleaned.split("/")
                or (len(cleaned) >= 2 and cleaned[1] == ":")
            ):
                continue
            normalized.append(cleaned.rstrip("/"))
            continue
        try:
            _resolved, rel_posix = resolve_safe_path(root, cleaned, for_write=True)
        except ValueError:
            continue
        normalized.append(rel_posix.rstrip("/"))
    return tuple(normalized)


def _path_matches_allowed(rel_posix: str, patterns: Sequence[str]) -> bool:
    if not patterns or not isinstance(rel_posix, str) or not rel_posix.strip() or "\x00" in rel_posix:
        return False
    norm = rel_posix.replace("\\", "/").strip("/")
    posix_path = PurePosixPath(norm)
    for pat in patterns:
        if not isinstance(pat, str) or not pat or "\x00" in pat:
            continue
        if pat == ".":
            return True
        has_glob = any(ch in pat for ch in ("*", "?", "["))
        if has_glob:
            if fnmatch.fnmatch(norm, pat) or posix_path.match(pat):
                return True
        elif norm == pat or norm.startswith(f"{pat}/"):
            return True
    return False


def _is_excluded_dir(rel_posix: str, dirname: str) -> bool:
    lower_name = dirname.lower()
    if lower_name in SEARCH_EXCLUDE_DIRS:
        return True
    if lower_name in {"credentials", ".aws", ".ssh"}:
        return True
    rel_lower = rel_posix.replace("\\", "/").strip("/").lower()
    return rel_lower == ".ops/captures" or rel_lower.startswith(".ops/captures/")


def _walk_safe_files(root: Path, base_dir: Path) -> list[tuple[Path, str]]:
    results: list[tuple[Path, str]] = []
    if base_dir.is_file():
        rel_posix = base_dir.resolve().relative_to(root).as_posix()
        if not is_forbidden_path(rel_posix, for_write=False):
            results.append((base_dir, rel_posix))
        return results

    for dirpath, dirnames, filenames in os.walk(base_dir):
        cur_dir = Path(dirpath).resolve()
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            child_rel = (cur_dir / d).relative_to(root).as_posix()
            if not _is_excluded_dir(child_rel, d):
                kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fpath = cur_dir / fname
            try:
                rel_posix = fpath.relative_to(root).as_posix()
            except ValueError:
                continue
            if is_forbidden_path(rel_posix, for_write=False):
                continue
            results.append((fpath, rel_posix))
    return results
