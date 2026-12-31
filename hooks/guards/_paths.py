"""Cross-platform path normalization, glob matching, and coordinator-dir checks."""

from __future__ import annotations

import ntpath
import os
import posixpath
import re
from pathlib import Path
from typing import Any

from ._context import _get_config_loader


_CRITICAL_GOVERNANCE_GLOBS: tuple[str, ...] = (
    "hooks/**",
    "fractalpus.config.json",
    ".ops/fractalpus.json",
    "scripts/org_bus.py",
    "scripts/pcp_engine.py",
    "scripts/config_loader.py",
)


_DOC_BASENAMES: frozenset[str] = frozenset({"readme.md", "llms.txt", "changelog.md"})


_CODE_EXTENSIONS: frozenset[str] = frozenset({".py", ".ts", ".js", ".rs", ".go"})


_CONFIG_EXTENSIONS: frozenset[str] = frozenset({".json", ".toml", ".yaml", ".yml"})


_CODE_PREFIXES: tuple[str, ...] = ("scripts/", "hooks/", "src/", "crates/", "packages/", "lib/")


_TEST_PREFIXES: tuple[str, ...] = ("tests/", "test/")


_DOC_PREFIXES: tuple[str, ...] = ("docs/", "pcp/")


def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX glob supporting `**/`, `**`, `*`, and `?`."""
    norm = pattern.replace("\\", "/").strip()
    if norm.startswith("./"):
        norm = norm[2:]
    out: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        if norm[i : i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
        elif norm[i : i + 2] == "**":
            out.append(".*")
            i += 2
        elif norm[i] == "*":
            out.append("[^/]*")
            i += 1
        elif norm[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(norm[i]))
            i += 1
    out.append("$")
    flags = re.IGNORECASE if os.name == "nt" else 0
    return re.compile("".join(out), flags)


def _strip_extended_length_prefix(raw: str) -> str:
    """Strip Windows extended-length prefixes (`\\\\?\\`, `//?/`, `\\\\?\\UNC\\`, `//?/UNC/`)."""
    s = raw.replace("\\", "/")
    low = s.lower()
    if low.startswith("//?/unc/"):
        return "//" + s[8:]
    if low.startswith("//?/"):
        return s[4:]
    return s


def _resolve_target_path(path_str: str, ws_root: Path | None) -> Path | None:
    """Normalize separators and resolve `path_str` against `ws_root` when relative."""
    raw = _strip_extended_length_prefix(path_str).strip()
    if not raw:
        return None
    try:
        p = Path(raw)
        if p.is_absolute() or ws_root is None:
            return p.resolve(strict=False)
        return (ws_root / p).resolve(strict=False)
    except (OSError, ValueError):
        return None


def _norm_path_key(path: Path) -> str:
    """Return a separator- and case-normalized string key for exact path comparison."""
    return os.path.normcase(os.path.normpath(str(path.resolve(strict=False))))


def _path_is_within(child: Path, parent: Path) -> bool:
    """Return True if `child` equals or lies inside `parent` (separator-safe)."""
    try:
        c = os.path.normcase(os.path.normpath(str(child.resolve(strict=False))))
        p = os.path.normcase(os.path.normpath(str(parent.resolve(strict=False))))
    except (OSError, ValueError):
        return False
    p_prefix = p.rstrip("\\/") + os.sep
    return c == p or c.startswith(p_prefix)


def _resolve_allowed_coordinator_dirs(payload: dict[str, Any], ws_root: Path | None) -> list[Path]:
    """Only trusted config can grant access outside the workspace."""
    if ws_root is None:
        return []
    try:
        paths = _get_config_loader().resolve_paths(cwd=str(ws_root))
    except Exception:
        return []
    if not isinstance(paths, dict):
        return []
    allowed: list[Path] = []
    for key in ("ops_runtime_dir", "shifts_dir"):
        raw = paths.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        resolved = _resolve_target_path(raw, ws_root)
        if resolved is None or resolved.parent == resolved or _path_is_within(ws_root, resolved):
            continue
        if _path_is_within(resolved, ws_root) and not _path_is_within(resolved, ws_root / ".ops"):
            continue
        allowed.append(resolved)
    return allowed


def _candidate_paths(path_str: str, ws_root: Path | None) -> list[str]:
    """Build normalized POSIX candidate strings for glob matching (traversal-safe)."""
    raw = _strip_extended_length_prefix(path_str).strip()
    if not raw:
        return []
    abs_p = _resolve_target_path(raw, ws_root)
    if ws_root is not None and abs_p is not None:
        try:
            abs_root = ws_root.resolve(strict=False)
            if _path_is_within(abs_p, abs_root):
                abs_p_str = os.path.normpath(str(abs_p))
                root_str = os.path.normpath(str(abs_root))
                if os.path.normcase(abs_p_str) == os.path.normcase(root_str):
                    return []
                rel = os.path.relpath(abs_p_str, root_str).replace("\\", "/")
                return [rel] if rel and rel != "." else []
            cands = [abs_p.as_posix()]
            for parent in abs_p.parents:
                if (parent / ".git").exists():
                    try:
                        cands.append(abs_p.relative_to(parent).as_posix())
                    except ValueError:
                        pass
                    break
            return cands
        except (OSError, ValueError):
            pass
    norm = posixpath.normpath(raw)
    if norm.startswith("./"):
        norm = norm[2:]
    return [norm] if norm and norm != "." else []


def _is_antigravity_brain_artifact_path(target: Path) -> bool:
    """Return True if resolved `target` lies inside `<...>/.gemini/antigravity/brain/<cid>/...`."""
    posix = _strip_extended_length_prefix(target.as_posix())
    parts = [seg for seg in posix.split("/") if seg]
    low_parts = [seg.lower() for seg in parts]
    for idx in range(len(low_parts) - 3):
        if (
            low_parts[idx] == ".gemini"
            and low_parts[idx + 1] == "antigravity"
            and low_parts[idx + 2] == "brain"
        ):
            cid = parts[idx + 3]
            if cid not in ("", ".", "..") and len(parts) > idx + 4:
                return True
    return False


def _is_antigravity_brain_plan_path(target: Path) -> bool:
    """Return True if resolved `target` is inside `<...>/.gemini/antigravity/brain/<cid>/...` outside `scratch/`."""
    posix = _strip_extended_length_prefix(target.as_posix())
    parts = [seg for seg in posix.split("/") if seg]
    low_parts = [seg.lower() for seg in parts]
    for idx in range(len(low_parts) - 3):
        if (
            low_parts[idx] == ".gemini"
            and low_parts[idx + 1] == "antigravity"
            and low_parts[idx + 2] == "brain"
        ):
            cid = parts[idx + 3]
            if cid in ("", ".", "..") or len(parts) <= idx + 4:
                continue
            if low_parts[idx + 4] == "scratch":
                return False
            return True
    return False


def _is_in_safe_repo_ops_plans(resolved: Path, ws_root: Path) -> bool:
    """Return True iff `resolved` lies canonically inside a non-symlinked `<ws_root>/.ops/plans/`."""
    try:
        canon_ws = ws_root.resolve(strict=False)
    except (OSError, ValueError):
        return False
    ops_dir = canon_ws / ".ops"
    plans_dir = ops_dir / "plans"
    if ops_dir.is_symlink() or plans_dir.is_symlink():
        return False
    try:
        ops_resolved = ops_dir.resolve(strict=False)
        plans_resolved = plans_dir.resolve(strict=False)
    except (OSError, ValueError):
        return False
    if os.path.normcase(os.path.normpath(str(ops_resolved))) != os.path.normcase(
        os.path.normpath(str(ops_dir))
    ):
        return False
    if os.path.normcase(os.path.normpath(str(plans_resolved))) != os.path.normcase(
        os.path.normpath(str(plans_dir))
    ):
        return False
    if _norm_path_key(resolved) == _norm_path_key(plans_resolved):
        return False
    return _path_is_within(resolved, plans_resolved)


_L0_OPS_PLAN_EXTENSIONS: frozenset[str] = frozenset({".md", ".json", ".yaml", ".yml"})


def _is_allowed_l0_plan_artifact(
    path_str: str,
    ws_root: Path | None,
    *,
    level: str,
) -> bool:
    """Allow L0 coordinators to write `.md` plan artifacts under brain/<cid>/ (non-scratch) or `.md`/`.json`/`.yaml`/`.yml` under `.ops/plans/`."""
    if str(level or "").strip().upper() != "L0":
        return False
    resolved = _resolve_target_path(path_str, ws_root)
    if resolved is None:
        return False
    suffix = resolved.suffix.lower()
    if ws_root is not None and _path_is_within(resolved, ws_root):
        return suffix in _L0_OPS_PLAN_EXTENSIONS and _is_in_safe_repo_ops_plans(resolved, ws_root)
    if suffix == ".md" and _is_antigravity_brain_plan_path(resolved):
        return True
    return False


def _is_l0_restricted_plan_non_md(
    path_str: str,
    ws_root: Path | None,
) -> bool:
    """Return True if `path_str` is a restricted non-`.md` file inside `brain/<cid>/` or `<ws_root>/.ops/plans/`."""
    resolved = _resolve_target_path(path_str, ws_root)
    if resolved is None:
        return False
    suffix = resolved.suffix.lower()
    if suffix == ".md":
        return False
    if _is_antigravity_brain_artifact_path(resolved):
        return True
    if ws_root is not None and _is_in_safe_repo_ops_plans(resolved, ws_root):
        return suffix not in _L0_OPS_PLAN_EXTENSIONS
    return False


def is_allowed_coordinator_path(
    path_str: str,
    allowed_globs: list[str],
    ws_root: Path | None,
    *,
    allowed_dirs: list[Path] | None = None,
) -> bool:
    """Return True if `path_str` matches an allowed glob or runtime coordinator directory."""
    target = _resolve_target_path(path_str, ws_root)
    if target is None:
        return False
    if any(root in target.parents for root in allowed_dirs or ()):
        return True
    # Allow Antigravity's own user-facing artifacts and scratch files under
    # <appDataDir>/.gemini/antigravity/brain/<cid>/** when enabled by allowed_globs,
    # while never relaxing workspace containment for any other external path.
    if _is_antigravity_brain_artifact_path(target) and _matches_any_glob(
        path_str, allowed_globs, ws_root
    ):
        return True
    # Workspace globs must never match an external repo's relative path or a
    # filename such as DONE.json outside the configured runtime directories.
    if ws_root is None or not _path_is_within(target, ws_root):
        return False
    return _matches_any_glob(path_str, allowed_globs, ws_root)


def _matches_any_glob(
    path_str: str,
    globs: list[str] | tuple[str, ...],
    ws_root: Path | None,
) -> bool:
    """Return True if `path_str` matches any glob in `globs`."""
    candidates = _candidate_paths(path_str, ws_root)
    if not candidates:
        return False
    compiled = [_compile_glob(g) for g in globs if isinstance(g, str) and g.strip()]
    for pat in compiled:
        for cand in candidates:
            if pat.match(cand):
                return True
    return False


def _is_critical_governance_path(path_str: str, ws_root: Path | None) -> bool:
    """Return True if `path_str` matches a critical governance or hook file."""
    return _matches_any_glob(path_str, _CRITICAL_GOVERNANCE_GLOBS, ws_root)


def _glob_top_level_pkg(glob_str: str) -> str | None:
    """Return the single top-level directory/package for a glob, or None if root/wildcard."""
    norm = glob_str.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm or norm.startswith("/"):
        return None
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return None
    first = parts[0]
    if any(ch in first for ch in ("*", "?", "[")):
        return None
    return first.lower()


def _classify_concern_bucket(norm_path: str) -> str | None:
    """Deterministically map a normalized file path to `tests`, `docs`, `config`, or `code`."""
    p = norm_path.replace("\\", "/").strip().lstrip("./").lower()
    if not p:
        return None
    parts = [seg for seg in p.split("/") if seg]
    basename = parts[-1] if parts else p
    ext = posixpath.splitext(basename)[1]

    if (
        p.startswith(_TEST_PREFIXES)
        or any(seg in ("tests", "test") for seg in parts[:-1])
        or (basename.startswith("test_") and ext == ".py")
        or basename.endswith("_test.py")
    ):
        return "tests"
    if (
        p.startswith(_DOC_PREFIXES)
        or any(seg in ("docs", "pcp") for seg in parts[:-1])
        or basename in _DOC_BASENAMES
        or ext == ".md"
    ):
        return "docs"
    if ext in _CONFIG_EXTENSIONS:
        return "config"
    if (
        p.startswith(_CODE_PREFIXES)
        or any(seg in ("scripts", "hooks", "src", "crates", "packages", "lib") for seg in parts[:-1])
        or ext in _CODE_EXTENSIONS
    ):
        return "code"
    return None


def _is_abs_path_cross_platform(raw: str) -> bool:
    """Return True if `raw` is an absolute POSIX or Windows path."""
    s = _strip_extended_length_prefix(raw).strip()
    if not s:
        return False
    return os.path.isabs(s) or ntpath.isabs(s) or posixpath.isabs(s)
