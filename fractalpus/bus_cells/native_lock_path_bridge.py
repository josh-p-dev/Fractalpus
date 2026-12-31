"""Native Pure-Blood S0 lock-path canonicalizer bridge with Python fallback.

Discovers the compiled ``lock_path_s0`` native binary when available and falls
back honestly to a deterministic pure-stdlib Python implementation when absent,
disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_LOCK_PATH_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_LOCK_PATH_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0
_LOCK_SUFFIX = ".lock"


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def resolve_lock_path_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``lock_path_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("lock_path_s0.exe", "lock_path_s0")
        if sys.platform == "win32"
        else ("lock_path_s0", "lock_path_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "lock_path_s0" / "target" / "release",
        Path("fractalpus-native") / "lock_path_s0" / "build",
        Path("fractalpus-native") / "lock_path_s0" / "target",
        Path("fractalpus-native") / "lock_path_s0",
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


def _lock_path_for_python(path: str) -> tuple[str, int, bool]:
    normalized = path.replace("\\", "/")
    if not normalized:
        return "", 0, False

    current = normalized
    stripped_count = 0
    while current.endswith(_LOCK_SUFFIX):
        next_len = len(current) - len(_LOCK_SUFFIX)
        if next_len == 0:
            return _LOCK_SUFFIX, stripped_count, (_LOCK_SUFFIX != path)
        current = current[:next_len]
        stripped_count += 1

    out = f"{current}{_LOCK_SUFFIX}" if current else _LOCK_SUFFIX
    changed = (out != path) and (out != normalized or "\\" in path)
    return out, stripped_count, changed


def normalize_lock_path(
    path: str,
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Canonicalize a lock path using native S0 when available."""
    if prefer_native and not _env_disabled():
        binary = resolve_lock_path_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is not None:
            res = _invoke_native(binary, {"op": "lock_path_for", "path": path})
            if res is not None:
                return res

    out_path, stripped_count, changed = _lock_path_for_python(path)
    return {
        "ok": True,
        "backend": "python_fallback",
        "input_path": path,
        "lock_path": out_path,
        "stripped_count": stripped_count,
        "changed": changed,
    }


def lock_path_for(
    path: str,
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
) -> str:
    """Return the idempotent canonical ``.lock`` path for ``path``."""
    resp = normalize_lock_path(
        path,
        binary_path=binary_path,
        repo_root=repo_root,
        prefer_native=prefer_native,
    )
    val = resp.get("lock_path")
    if isinstance(val, str):
        return val
    fallback_path, _, _ = _lock_path_for_python(path)
    return fallback_path


def self_test(
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Return engine metadata from native S0 or honest Python fallback."""
    if prefer_native and not _env_disabled():
        binary = resolve_lock_path_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is not None:
            res = _invoke_native(binary, {"op": "self_test"})
            if res is not None:
                return res
    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": "lock_path_s0",
        "version": "0.1.0",
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for canonicalizing lock paths or running ``--self-test``."""
    parser = argparse.ArgumentParser(description="Canonicalize lock paths via lock_path_s0.")
    parser.add_argument("path", nargs="?", default="", help="Input file or lock path.")
    parser.add_argument("--self-test", action="store_true", help="Emit backend metadata JSON.")
    parser.add_argument("--json", action="store_true", help="Emit full JSON response.")
    parser.add_argument("--no-native", action="store_true", help="Force pure-Python fallback.")
    args = parser.parse_args(argv)

    prefer_native = not args.no_native
    if args.self_test:
        print(json.dumps(self_test(prefer_native=prefer_native)))
        return 0

    if args.json:
        print(json.dumps(normalize_lock_path(args.path, prefer_native=prefer_native)))
        return 0

    print(lock_path_for(args.path, prefer_native=prefer_native))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
