"""Native Pure-Blood S0 sniper-file allowlist & worktree-relative path normalizer bridge.

Discovers the compiled ``sniper_scope_s0`` native binary when available and
falls back honestly to a deterministic pure-stdlib Python implementation when
absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_SNIPER_SCOPE_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_SNIPER_SCOPE_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def _collapse_slashes(s: str) -> str:
    out: list[str] = []
    prev_slash = False
    for ch in s:
        if ch == "/":
            if not prev_slash:
                out.append("/")
                prev_slash = True
        else:
            out.append(ch)
            prev_slash = False
    return "".join(out)


def _strip_leading_dot_slash(s: str) -> str:
    cur = s
    while cur.startswith("./"):
        cur = cur[2:]
    return cur


def _strip_trailing_slash(s: str) -> str:
    cur = s
    while len(cur) > 1 and cur.endswith("/"):
        cur = cur[:-1]
    return cur


def _has_drive_prefix(s: str) -> bool:
    if len(s) < 2:
        return False
    return s[0].isalpha() and s[1] == ":"


def _has_traversal_segment(s: str) -> bool:
    if s == ".." or s.startswith("../") or s.endswith("/.."):
        return True
    return "/../" in s


def _normalize_path_python(raw_path: str, worktree_root: str = "") -> dict[str, Any]:
    trimmed = raw_path.strip()
    if not trimmed:
        return {
            "ok": True,
            "valid": False,
            "normalized": "",
            "reason": "empty_path",
            "backend": "python_fallback",
        }

    p = _collapse_slashes(trimmed.replace("\\", "/"))
    root_trim = worktree_root.strip()
    if root_trim:
        root_norm = _strip_trailing_slash(_collapse_slashes(root_trim.replace("\\", "/")))
        root_prefix = root_norm + "/"
        if p == root_norm:
            return {
                "ok": True,
                "valid": False,
                "normalized": "",
                "reason": "empty_path",
                "backend": "python_fallback",
            }
        p = p.removeprefix(root_prefix)

    p = _strip_leading_dot_slash(p)
    if not p or p == ".":
        return {
            "ok": True,
            "valid": False,
            "normalized": "",
            "reason": "empty_path",
            "backend": "python_fallback",
        }

    if _has_traversal_segment(p):
        return {
            "ok": True,
            "valid": False,
            "normalized": "",
            "reason": "path_traversal",
            "backend": "python_fallback",
        }

    if p.startswith("/") or _has_drive_prefix(p):
        return {
            "ok": True,
            "valid": False,
            "normalized": "",
            "reason": "absolute_path",
            "backend": "python_fallback",
        }

    return {
        "ok": True,
        "valid": True,
        "normalized": p,
        "reason": "",
        "backend": "python_fallback",
    }


def _match_pattern(norm_path: str, raw_pattern: str) -> bool:
    pat = _strip_leading_dot_slash(_collapse_slashes(raw_pattern.strip().replace("\\", "/")))
    if not pat:
        return False
    if norm_path == pat:
        return True
    if pat.endswith("/"):
        return norm_path.startswith(pat)
    if pat.endswith("/**"):
        return norm_path.startswith(pat[:-2])
    if pat.endswith("/*"):
        return norm_path.startswith(pat[:-1])
    if pat.startswith("*"):
        return norm_path.endswith(pat[1:])
    return False


def _is_default_sensitive(norm_path: str) -> bool:
    if norm_path == ".env" or norm_path.endswith("/.env") or "/.env." in norm_path:
        return True
    if norm_path.startswith(".env."):
        return True
    if norm_path == ".git" or norm_path.startswith(".git/") or "/.git/" in norm_path:
        return True
    return norm_path.endswith((".pem", ".key", "id_rsa"))


def _check_scope_python(
    paths: list[str],
    allowlist: list[str],
    denylist: list[str] | None = None,
    worktree_root: str = "",
) -> dict[str, Any]:
    deny = denylist or []
    allowed: list[str] = []
    rejected: list[dict[str, str]] = []

    for raw in paths:
        norm_res = _normalize_path_python(raw, worktree_root)
        if not norm_res["valid"]:
            rejected.append({"path": raw, "reason": norm_res["reason"]})
            continue
        norm = norm_res["normalized"]
        if _is_default_sensitive(norm) or any(_match_pattern(norm, pat) for pat in deny):
            rejected.append({"path": norm, "reason": "denied_path"})
        elif not any(_match_pattern(norm, pat) for pat in allowlist):
            rejected.append({"path": norm, "reason": "not_in_allowlist"})
        else:
            allowed.append(norm)

    return {
        "ok": True,
        "all_allowed": len(rejected) == 0,
        "allowed": allowed,
        "rejected": rejected,
        "backend": "python_fallback",
    }


def resolve_sniper_scope_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``sniper_scope_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("sniper_scope_s0.exe", "sniper_scope_s0")
        if sys.platform == "win32"
        else ("sniper_scope_s0", "sniper_scope_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "sniper_scope_s0" / "target" / "release",
        Path("fractalpus-native") / "sniper_scope_s0" / "build",
        Path("fractalpus-native") / "sniper_scope_s0" / "target",
        Path("fractalpus-native") / "sniper_scope_s0",
    )

    search_roots: list[Path] = []
    if repo_root is not None:
        search_roots.append(Path(repo_root).resolve())
    else:
        here = Path(__file__).resolve()
        if len(here.parents) >= 3:
            search_roots.append(here.parents[2])
        cwd = Path.cwd().resolve()
        if cwd not in search_roots:
            search_roots.append(cwd)

    for root in search_roots:
        for rel_dir in rel_dirs:
            for name in exe_names:
                cand = root / rel_dir / name
                if cand.is_file():
                    return cand
    return None


def _invoke_native(binary: Path, payload: dict[str, Any]) -> dict[str, Any] | None:
    request_json = json.dumps(payload, ensure_ascii=False)
    try:
        proc = subprocess.run(
            [str(binary)],
            input=request_json,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_DEFAULT_SUBPROCESS_TIMEOUT_S,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    raw_out = (proc.stdout or "").strip()
    if proc.returncode != 0 or not raw_out:
        return None
    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) and parsed.get("ok") is True else None


def normalize_path(
    path: str,
    *,
    worktree_root: str = "",
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Normalize a sniper target path to worktree-relative POSIX form."""
    if prefer_native and not _env_disabled():
        binary = resolve_sniper_scope_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is not None:
            res = _invoke_native(
                binary,
                {
                    "op": "normalize_path",
                    "path": path,
                    "worktree_root": worktree_root,
                    "paths": [],
                    "allowlist": [],
                    "denylist": [],
                },
            )
            if res is not None:
                return res
    return _normalize_path_python(path, worktree_root)


def check_scope(
    paths: list[str],
    allowlist: list[str],
    *,
    denylist: list[str] | None = None,
    worktree_root: str = "",
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Validate candidate sniper paths against allowlist and sensitive-path rules."""
    deny = list(denylist) if denylist is not None else []
    if prefer_native and not _env_disabled():
        binary = resolve_sniper_scope_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is not None:
            res = _invoke_native(
                binary,
                {
                    "op": "check_scope",
                    "path": "",
                    "worktree_root": worktree_root,
                    "paths": list(paths),
                    "allowlist": list(allowlist),
                    "denylist": deny,
                },
            )
            if res is not None:
                return res
    return _check_scope_python(list(paths), list(allowlist), deny, worktree_root)


def self_test(
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Return engine metadata from native S0 or honest Python fallback."""
    if prefer_native and not _env_disabled():
        binary = resolve_sniper_scope_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is not None:
            res = _invoke_native(
                binary,
                {
                    "op": "self_test",
                    "path": "",
                    "worktree_root": "",
                    "paths": [],
                    "allowlist": [],
                    "denylist": [],
                },
            )
            if res is not None:
                return res
    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": "sniper_scope_s0",
        "version": "0.1.0",
    }
