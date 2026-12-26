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


_SPILLOVER_OPS_COORDINATOR_GLOBS: tuple[str, ...] = (
    # Windows external spillover ops paths (outside ws_root)
    "?:/**/*-ops-fast/**",
    "?:/*-ops-fast/**",
    "?:/**/fractalpus-ops*/**",
    "?:/*fractalpus-ops*/**",
    "?:/**/cos_pr_leases/**",
    # POSIX external spillover ops paths (outside ws_root)
    "/**/*-ops-fast/**",
    "/*-ops-fast/**",
    "/**/fractalpus-ops*/**",
    "/*fractalpus-ops*/**",
    "/**/cos_pr_leases/**",
    # Repo-ops local lease directory
    ".ops/cos_pr_leases/**",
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


def _is_safe_coordinator_dir(
    resolved: Path,
    ws_root: Path | None,
    *,
    allow_ws_ops_only: bool = False,
) -> bool:
    """Return True if `resolved` is safe to exempt as a coordinator runtime dir."""
    if ws_root is not None:
        if _path_is_within(ws_root, resolved):
            return False
        if (
            allow_ws_ops_only
            and _path_is_within(resolved, ws_root)
            and not _path_is_within(resolved, ws_root / ".ops")
        ):
            return False
    return True


def _resolve_allowed_coordinator_dirs(payload: dict[str, Any], ws_root: Path | None) -> list[Path]:
    """Dynamically resolve allowed coordinator runtime dirs (excluding `ws_root` and its ancestors)."""
    raw_dirs: list[tuple[str, bool]] = []
    cwd_arg = str(ws_root) if ws_root is not None else None
    resolver = getattr(_get_config_loader(), "resolve_paths", None)
    if callable(resolver):
        try:
            paths_cfg = resolver(cwd=cwd_arg)
            if isinstance(paths_cfg, dict):
                for key in ("ops_runtime_dir", "shifts_dir"):
                    val = paths_cfg.get(key)
                    if isinstance(val, str) and val.strip():
                        raw_dirs.append((val.strip(), False))
        except Exception:
            pass

    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        raw_dirs.append((art_dir.strip(), False))

    for env_key in ("FRACTALPUS_OPS_DIR", "FRACTALPUS_SPILLOVER_OPS_DIR"):
        env_val = os.environ.get(env_key)
        if isinstance(env_val, str) and env_val.strip():
            raw_dirs.append((env_val.strip(), True))

    allowed: list[Path] = []
    seen: set[str] = set()
    for raw, allow_ws_ops_only in raw_dirs:
        resolved = _resolve_target_path(raw, ws_root)
        if resolved is None:
            continue
        if not _is_safe_coordinator_dir(resolved, ws_root, allow_ws_ops_only=allow_ws_ops_only):
            continue
        key = _norm_path_key(resolved)
        if key not in seen:
            seen.add(key)
            allowed.append(resolved)
    return allowed


def _resolve_spillover_ops_globs(
    ws_root: Path | None,
    *,
    cfg: dict[str, Any] | None = None,
) -> list[str]:
    """Return spillover ops coordinator globs plus resolved ops runtime and env spillover dirs."""
    globs: list[str] = list(_SPILLOVER_OPS_COORDINATOR_GLOBS)
    dynamic_raw: list[str] = []

    if isinstance(cfg, dict):
        paths_section = cfg.get("paths")
        if isinstance(paths_section, dict):
            val = paths_section.get("ops_runtime_dir")
            if isinstance(val, str) and val.strip():
                dynamic_raw.append(val.strip())
    elif cfg is None:
        cwd_arg = str(ws_root) if ws_root is not None else None
        resolver = getattr(_get_config_loader(), "resolve_paths", None)
        if callable(resolver):
            try:
                paths_cfg = resolver(cwd=cwd_arg)
                if isinstance(paths_cfg, dict):
                    val = paths_cfg.get("ops_runtime_dir")
                    if isinstance(val, str) and val.strip():
                        dynamic_raw.append(val.strip())
            except Exception:
                pass

    for env_key in ("FRACTALPUS_OPS_DIR", "FRACTALPUS_SPILLOVER_OPS_DIR"):
        env_val = os.environ.get(env_key)
        if isinstance(env_val, str) and env_val.strip():
            dynamic_raw.append(env_val.strip())

    for raw in dynamic_raw:
        resolved = _resolve_target_path(raw, ws_root)
        if resolved is None:
            continue
        if not _is_safe_coordinator_dir(resolved, ws_root, allow_ws_ops_only=True):
            continue
        globs.append(f"{resolved.as_posix().rstrip('/')}/**")

    deduped: list[str] = []
    seen: set[str] = set()
    for g in globs:
        if g not in seen:
            seen.add(g)
            deduped.append(g)
    return deduped


def _candidate_paths(path_str: str, ws_root: Path | None) -> list[str]:
    """Build normalized POSIX candidate strings for glob matching (traversal-safe)."""
    raw = _strip_extended_length_prefix(path_str).strip()
    if not raw:
        return []
    abs_p = _resolve_target_path(raw, ws_root)
    if ws_root is not None and abs_p is not None:
        try:
            abs_root = ws_root.resolve(strict=False)
            rel = abs_p.relative_to(abs_root)
            return [rel.as_posix()]
        except ValueError:
            cands = [abs_p.as_posix()]
            for parent in abs_p.parents:
                if (parent / ".git").exists():
                    try:
                        cands.append(abs_p.relative_to(parent).as_posix())
                    except ValueError:
                        pass
                    break
            return cands
        except OSError:
            pass
    norm = posixpath.normpath(raw)
    if norm.startswith("./"):
        norm = norm[2:]
    return [norm] if norm and norm != "." else []


def is_allowed_coordinator_path(
    path_str: str,
    allowed_globs: list[str],
    ws_root: Path | None,
    *,
    allowed_dirs: list[Path] | None = None,
) -> bool:
    """Return True if `path_str` matches an allowed glob or runtime coordinator directory."""
    if allowed_dirs:
        target_path = _resolve_target_path(path_str, ws_root)
        if target_path is not None:
            for d in allowed_dirs:
                if _path_is_within(target_path, d):
                    return True
    candidates = _candidate_paths(path_str, ws_root)
    if not candidates:
        return False
    compiled = [_compile_glob(g) for g in allowed_globs]
    for pat in compiled:
        for cand in candidates:
            if pat.match(cand):
                return True
    return False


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
