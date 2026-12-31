"""Native Pure-Blood S0 git lock probe bridge.

Discovers the compiled ``git_lock_probe_s0`` native binary when available and
falls back honestly to a deterministic pure-stdlib Python parity implementation
when absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_GIT_LOCK_PROBE_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_GIT_LOCK_PROBE_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_STALE_AFTER_SECONDS = 120.0
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0
_ENGINE_NAME = "git_lock_probe_s0"

_TOP_LEVEL_LOCK_NAMES: tuple[str, ...] = (
    "index.lock",
    "HEAD.lock",
    "packed-refs.lock",
    "config.lock",
    "shallow.lock",
    "COMMIT_EDITMSG.lock",
    "MERGE_HEAD.lock",
    "CHERRY_PICK_HEAD.lock",
    "REVERT_HEAD.lock",
    "ORIG_HEAD.lock",
    "FETCH_HEAD.lock",
)


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def resolve_git_lock_probe_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``git_lock_probe_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("git_lock_probe_s0.exe", "git_lock_probe_s0")
        if sys.platform == "win32"
        else ("git_lock_probe_s0", "git_lock_probe_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "git_lock_probe_s0" / "target" / "release",
        Path("fractalpus-native") / "git_lock_probe_s0" / "build",
        Path("fractalpus-native") / "git_lock_probe_s0" / "target",
        Path("fractalpus-native") / "git_lock_probe_s0",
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


def _resolve_git_dir(repo_path: Path) -> Path:
    """Resolve ``.git`` directory (supporting linked worktree ``gitdir:`` files)."""
    dot_git = repo_path / ".git"
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return dot_git
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("gitdir:"):
                raw = stripped.split(":", 1)[1].strip()
                if raw:
                    target = Path(raw)
                    if not target.is_absolute():
                        target = repo_path / target
                    return target.resolve()
    return dot_git


def collect_lock_candidates(repo_path: str | Path) -> tuple[str, list[dict[str, Any]]]:
    """Enumerate existing lock files under ``.git`` and ``.git/worktrees/*``."""
    git_dir = _resolve_git_dir(Path(repo_path))
    candidates: list[dict[str, Any]] = []
    if not git_dir.is_dir():
        return str(git_dir), candidates

    for lock_name in _TOP_LEVEL_LOCK_NAMES:
        cand = git_dir / lock_name
        if cand.is_file():
            try:
                mtime = cand.stat().st_mtime
            except OSError:
                continue
            candidates.append(
                {
                    "path": str(cand),
                    "lock_name": lock_name,
                    "scope": "main",
                    "mtime_epoch_seconds": float(mtime),
                }
            )

    worktrees_dir = git_dir / "worktrees"
    if worktrees_dir.is_dir():
        try:
            wt_entries = sorted(worktrees_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            wt_entries = []
        for wt_dir in wt_entries:
            if not wt_dir.is_dir():
                continue
            for lock_name in _TOP_LEVEL_LOCK_NAMES:
                cand = wt_dir / lock_name
                if cand.is_file():
                    try:
                        mtime = cand.stat().st_mtime
                    except OSError:
                        continue
                    candidates.append(
                        {
                            "path": str(cand),
                            "lock_name": lock_name,
                            "scope": f"worktree:{wt_dir.name}",
                            "mtime_epoch_seconds": float(mtime),
                        }
                    )

    return str(git_dir), candidates


def _probe_python_reference(
    *,
    git_dir: str,
    candidates: list[dict[str, Any]],
    stale_after_seconds: float,
    now_epoch_seconds: float,
    live_git_pids: list[int],
    fallback_reason: str | None,
    t0_ns: int,
) -> dict[str, Any]:
    """Deterministic pure-stdlib parity implementation of ``git_lock_probe_s0``."""
    has_live_git = len(live_git_pids) > 0
    locks: list[dict[str, Any]] = []
    stale_count = 0

    for cand in candidates:
        raw_age = now_epoch_seconds - float(cand["mtime_epoch_seconds"])
        age = max(0.0, raw_age)
        if has_live_git:
            is_stale = False
            reason = "live_git_process"
        elif age > stale_after_seconds:
            is_stale = True
            reason = "stale_age_no_live_git"
            stale_count += 1
        else:
            is_stale = False
            reason = "fresh_lock"
        locks.append(
            {
                "path": str(cand["path"]),
                "lock_name": str(cand["lock_name"]),
                "scope": str(cand["scope"]),
                "age_seconds": age,
                "is_stale": is_stale,
                "reason": reason,
            }
        )

    elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
    result: dict[str, Any] = {
        "ok": True,
        "backend": "python_fallback",
        "engine": _ENGINE_NAME,
        "git_dir": git_dir,
        "stale_after_seconds": float(stale_after_seconds),
        "lock_count": len(locks),
        "stale_count": stale_count,
        "live_git_pids": live_git_pids,
        "locks": locks,
        "used_native": False,
        "elapsed_ms": elapsed_ms,
    }
    if fallback_reason is not None:
        result["fallback_reason"] = fallback_reason
    return result


def probe_git_locks(
    repo_path: str | Path,
    *,
    stale_after_seconds: float = _DEFAULT_STALE_AFTER_SECONDS,
    now_epoch_seconds: float | None = None,
    live_git_pids: Sequence[int] | None = None,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    timeout_s: float = _DEFAULT_SUBPROCESS_TIMEOUT_S,
) -> dict[str, Any]:
    """Probe ``.git`` and linked worktree lock files via native S0 or Python fallback."""
    t0_ns = time.perf_counter_ns()
    now_s = float(time.time() if now_epoch_seconds is None else now_epoch_seconds)
    pids = [int(p) for p in (live_git_pids or ())]
    git_dir, candidates = collect_lock_candidates(repo_path)

    if _env_disabled():
        return _probe_python_reference(
            git_dir=git_dir,
            candidates=candidates,
            stale_after_seconds=stale_after_seconds,
            now_epoch_seconds=now_s,
            live_git_pids=pids,
            fallback_reason="disabled_by_env",
            t0_ns=t0_ns,
        )

    bin_path = resolve_git_lock_probe_s0_binary(
        binary_path=binary_path,
        repo_root=repo_root,
    )
    if bin_path is None:
        return _probe_python_reference(
            git_dir=git_dir,
            candidates=candidates,
            stale_after_seconds=stale_after_seconds,
            now_epoch_seconds=now_s,
            live_git_pids=pids,
            fallback_reason="binary_not_found",
            t0_ns=t0_ns,
        )

    payload = json.dumps(
        {
            "op": "probe",
            "git_dir": git_dir,
            "stale_after_seconds": float(stale_after_seconds),
            "now_epoch_seconds": now_s,
            "live_git_pids": pids,
            "candidates": candidates,
        }
    )

    try:
        proc = subprocess.run(
            [str(bin_path)],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _probe_python_reference(
            git_dir=git_dir,
            candidates=candidates,
            stale_after_seconds=stale_after_seconds,
            now_epoch_seconds=now_s,
            live_git_pids=pids,
            fallback_reason=f"subprocess_error:{type(exc).__name__}",
            t0_ns=t0_ns,
        )

    if proc.returncode != 0:
        return _probe_python_reference(
            git_dir=git_dir,
            candidates=candidates,
            stale_after_seconds=stale_after_seconds,
            now_epoch_seconds=now_s,
            live_git_pids=pids,
            fallback_reason=f"nonzero_exit:{proc.returncode}",
            t0_ns=t0_ns,
        )

    try:
        parsed = json.loads(proc.stdout.strip())
    except json.JSONDecodeError:
        return _probe_python_reference(
            git_dir=git_dir,
            candidates=candidates,
            stale_after_seconds=stale_after_seconds,
            now_epoch_seconds=now_s,
            live_git_pids=pids,
            fallback_reason="invalid_json_output",
            t0_ns=t0_ns,
        )

    if not isinstance(parsed, dict) or not parsed.get("ok"):
        return _probe_python_reference(
            git_dir=git_dir,
            candidates=candidates,
            stale_after_seconds=stale_after_seconds,
            now_epoch_seconds=now_s,
            live_git_pids=pids,
            fallback_reason="invalid_response_payload",
            t0_ns=t0_ns,
        )

    parsed["elapsed_ms"] = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
    parsed["used_native"] = True
    return parsed
