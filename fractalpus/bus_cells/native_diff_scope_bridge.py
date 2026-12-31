"""Native Pure-Blood S0 diff-scope & owned-glob verifier bridge with Python fallback.

Discovers the compiled ``diff_scope_s0`` native binary when available and falls
back honestly to a deterministic pure-stdlib Python implementation with exact
parity when absent, disabled, or failing.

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

_ENV_BIN_VAR = "FRACTALPUS_DIFF_SCOPE_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_DIFF_SCOPE_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def _normalize_path(raw: str) -> tuple[str, bool]:
    """Normalize path separators, collapse slashes, strip leading './' and '/', trailing '/'."""
    cleaned = raw.strip().replace("\\", "/")
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    while cleaned.startswith(("./", "/")):
        if cleaned.startswith("./"):
            cleaned = cleaned[2:]
        elif cleaned.startswith("/"):
            cleaned = cleaned[1:]
    ended_with_slash = cleaned.endswith("/") and len(cleaned) > 0
    while cleaned.endswith("/"):
        cleaned = cleaned[:-1]
    return cleaned, ended_with_slash


def _split_segments(path: str) -> list[str]:
    return [seg for seg in path.split("/") if seg]


def _segment_matches(pat: str, text: str) -> bool:
    m, n = len(pat), len(text)
    cols = n + 1
    dp = [False] * ((m + 1) * cols)
    dp[0] = True
    for i in range(1, m + 1):
        if pat[i - 1] == "*":
            dp[i * cols] = dp[(i - 1) * cols]
    for i in range(1, m + 1):
        pc = pat[i - 1]
        for j in range(1, n + 1):
            if pc == "*":
                dp[i * cols + j] = dp[(i - 1) * cols + j] or dp[i * cols + (j - 1)]
            elif pc == "?" or pc == text[j - 1]:
                dp[i * cols + j] = dp[(i - 1) * cols + (j - 1)]
    return dp[m * cols + n]


def _glob_matches_segments(pat_segs: list[str], path_segs: list[str]) -> bool:
    m, n = len(pat_segs), len(path_segs)
    cols = n + 1
    dp = [False] * ((m + 1) * cols)
    dp[0] = True
    for i in range(1, m + 1):
        if pat_segs[i - 1] == "**":
            dp[i * cols] = dp[(i - 1) * cols]
    for i in range(1, m + 1):
        ps = pat_segs[i - 1]
        for j in range(1, n + 1):
            if ps == "**":
                dp[i * cols + j] = dp[(i - 1) * cols + j] or dp[i * cols + (j - 1)]
            elif _segment_matches(ps, path_segs[j - 1]):
                dp[i * cols + j] = dp[(i - 1) * cols + (j - 1)]
    return dp[m * cols + n]


def _compile_globs(globs: list[str] | tuple[str, ...] | None) -> list[list[str]]:
    compiled: list[list[str]] = []
    if not globs:
        return compiled
    for raw_g in globs:
        norm, is_dir_hint = _normalize_path(str(raw_g))
        if not norm:
            continue
        segs = _split_segments(norm)
        if is_dir_hint:
            segs.append("**")
        compiled.append(segs)
    return compiled


def resolve_diff_scope_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``diff_scope_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("diff_scope_s0.exe", "diff_scope_s0")
        if sys.platform == "win32"
        else ("diff_scope_s0", "diff_scope_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "diff_scope_s0" / "target" / "release",
        Path("fractalpus-native") / "diff_scope_s0" / "build",
        Path("fractalpus-native") / "diff_scope_s0" / "target",
        Path("fractalpus-native") / "diff_scope_s0",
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
    if not raw_out:
        return None
    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or parsed.get("backend") != "blood_s0":
        return None
    if proc.returncode not in (0, 1):
        return None
    return parsed


def _check_scope_python(
    changed_paths: list[str] | tuple[str, ...],
    owned_globs: list[str] | tuple[str, ...],
    forbidden_globs: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    owned_segs = _compile_globs(owned_globs)
    forbidden_segs = _compile_globs(forbidden_globs)

    in_scope: list[str] = []
    out_of_scope: list[str] = []
    conflicts: list[str] = []

    for raw_p in changed_paths:
        norm, _ = _normalize_path(str(raw_p))
        if not norm:
            continue
        p_segs = _split_segments(norm)
        if any(_glob_matches_segments(fg, p_segs) for fg in forbidden_segs):
            conflicts.append(norm)
        elif any(_glob_matches_segments(og, p_segs) for og in owned_segs):
            in_scope.append(norm)
        else:
            out_of_scope.append(norm)

    return {
        "ok": len(out_of_scope) == 0 and len(conflicts) == 0,
        "backend": "python_fallback",
        "in_scope": in_scope,
        "out_of_scope": out_of_scope,
        "conflicts": conflicts,
    }


def check_scope(
    changed_paths: list[str] | tuple[str, ...],
    owned_globs: list[str] | tuple[str, ...],
    forbidden_globs: list[str] | tuple[str, ...] | None = None,
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Verify changed paths fall within owned_globs and avoid forbidden_globs."""
    if prefer_native and not _env_disabled():
        binary = resolve_diff_scope_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is not None:
            payload: dict[str, Any] = {
                "op": "check_scope",
                "changed_paths": list(changed_paths),
                "owned_globs": list(owned_globs),
            }
            if forbidden_globs is not None:
                payload["forbidden_globs"] = list(forbidden_globs)
            res = _invoke_native(binary, payload)
            if res is not None:
                return res
    return _check_scope_python(changed_paths, owned_globs, forbidden_globs)


def self_test(
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Return engine metadata from native S0 or honest Python fallback."""
    if prefer_native and not _env_disabled():
        binary = resolve_diff_scope_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is not None:
            res = _invoke_native(binary, {"op": "self_test"})
            if res is not None:
                return res
    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": "diff_scope_s0",
        "version": "0.1.0",
    }
