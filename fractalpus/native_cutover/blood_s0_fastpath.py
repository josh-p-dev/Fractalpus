"""Blood S0 fast-path bridge for Track Q (`skip_dirs` & `hygiene_fast`) + `.ops/.cache` store.

Pure Python 3.10+ stdlib only. Uses :mod:`fractalpus.native_cutover.blood_path`
for <5ms zero-subprocess binary discovery and :func:`fractalpus.infra.subprocess_util.run_hidden`
for any native subprocess invocation (zero Windows console flashes), with
zero-overhead pure-Python fallbacks when the native binary is unavailable or fails.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.infra.subprocess_util import run_hidden
from fractalpus.native_cutover.blood_path import locate_blood, locate_fractalpus_native
from fractalpus.native_cutover.cutover_resolver_cell import (
    resolve_verified_ops_native_binary,
)
from fractalpus.native_cutover.fastpath_fallback_guard import validate_native_output

# Canonical skip-dir set aligned 1:1 with `fractalpus-native/architect/skip_dirs.blood`.
CANONICAL_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".worktrees",
        ".worktree",
        "worktrees",
        ".ops",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        ".nox",
        ".eggs",
        "target",
        "dist",
        "build",
        ".next",
        ".nuxt",
        ".cache",
        ".blood",
        ".godot",
        ".import",
        "coverage",
        "htmlcov",
        "vendor",
        "third_party",
        ".idea",
        ".vscode",
        ".gradle",
        ".terraform",
        "site-packages",
    }
)

_NATIVE_PROBE_LOCK = threading.Lock()
_NATIVE_BIN_CACHE: dict[tuple[str, str], Path | None] = {}
_NATIVE_SUBCMD_SUPPORTED: dict[tuple[str, str], bool] = {}
_NATIVE_SUBCMD_REASON: dict[tuple[str, str], str] = {}

# Minimum batch size before paying subprocess IPC overhead for native skip_dirs.
_NATIVE_SKIP_DIRS_MIN_BATCH = 256

# Linear regexes for pure-Python hygiene_fast fallback (zero catastrophic backtracking).
_LOCAL_USER_PATH_RE = re.compile(
    r"(?:C:[\\/]+Users[\\/]+|/Users/|/home/)(?!<user>|example|runner|ubuntu|runneradmin)[A-Za-z0-9_.-]+[\\/]"
)
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|xox[baprs]-[0-9A-Za-z-]{10,})\b"
)
_FORBIDDEN_BASENAMES: frozenset[str] = frozenset(
    {
        ".env",
        ".env.local",
        ".env.production",
        "id_rsa",
        "id_ed25519",
    }
)


def _resolve_native_bin(
    repo_root: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Memoized <5ms lookup for ``fractalpus-native`` binary."""
    if env is not None:
        return locate_fractalpus_native(env=env, repo_root=repo_root)
    root_key = str(Path(repo_root).resolve()) if repo_root is not None else ""
    env_override = os.environ.get("FRACTALPUS_NATIVE_BIN", "").strip()
    cache_key = (root_key, env_override)
    with _NATIVE_PROBE_LOCK:
        if cache_key in _NATIVE_BIN_CACHE:
            return _NATIVE_BIN_CACHE[cache_key]
    found = locate_fractalpus_native(repo_root=repo_root)
    with _NATIVE_PROBE_LOCK:
        _NATIVE_BIN_CACHE[cache_key] = found
    return found


def clear_fastpath_caches() -> None:
    """Clear memoized native binary and subcommand capability caches (for tests)."""
    with _NATIVE_PROBE_LOCK:
        _NATIVE_BIN_CACHE.clear()
        _NATIVE_SUBCMD_SUPPORTED.clear()
        _NATIVE_SUBCMD_REASON.clear()


def fastpath_status(
    repo_root: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return lightweight availability status for Blood S0 fast-path runners."""
    native_bin = _resolve_native_bin(repo_root=repo_root, env=env)
    blood_bin = locate_blood(env=env, repo_root=repo_root)
    return {
        "native_bin": str(native_bin) if native_bin is not None else None,
        "blood_bin": str(blood_bin) if blood_bin is not None else None,
        "native_available": native_bin is not None,
        "blood_available": blood_bin is not None,
        "canonical_skip_dirs_count": len(CANONICAL_SKIP_DIRS),
    }


# ---------------------------------------------------------------------------
# Track Q1: `skip_dirs` canonical classifier & batch filter
# ---------------------------------------------------------------------------


def is_canonical_skip_dir(segment: str) -> bool:
    """Return True if ``segment`` is a canonical skip directory (Blood S0 parity)."""
    if not segment:
        return False
    if segment in CANONICAL_SKIP_DIRS:
        return True
    return len(segment) > 9 and segment.endswith(".egg-info")


def should_skip_rel_path(rel_path: str) -> bool:
    """Return True if any path segment in ``rel_path`` is a canonical skip directory."""
    if not rel_path:
        return False
    normalized = rel_path.replace("\\", "/")
    for seg in normalized.split("/"):
        if seg and seg != "." and seg != ".." and is_canonical_skip_dir(seg):
            return True
    return False


def prune_dirnames_in_place(
    dirnames: list[str],
    extra_skip: Collection[str] | None = None,
) -> None:
    """Prune canonical skip dirs (and optional ``extra_skip``) in-place for ``os.walk``."""
    if extra_skip:
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in CANONICAL_SKIP_DIRS
            and d not in extra_skip
            and not (len(d) > 9 and d.endswith(".egg-info"))
        )
    else:
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in CANONICAL_SKIP_DIRS
            and not (len(d) > 9 and d.endswith(".egg-info"))
        )


def _record_subcmd_status(key: tuple[str, str], supported: bool, reason: str = "") -> None:
    with _NATIVE_PROBE_LOCK:
        _NATIVE_SUBCMD_SUPPORTED[key] = supported
        if reason:
            _NATIVE_SUBCMD_REASON[key] = reason
        else:
            _NATIVE_SUBCMD_REASON.pop(key, None)


def _get_subcmd_reason(key: tuple[str, str], default: str = "native_subcmd_unsupported") -> str:
    with _NATIVE_PROBE_LOCK:
        return _NATIVE_SUBCMD_REASON.get(key, default)


def _try_native_filter_paths(
    native_bin: Path,
    paths: Sequence[str],
    timeout_sec: float = 5.0,
) -> dict[str, Any] | None:
    key = (str(native_bin), "skip-dirs")
    with _NATIVE_PROBE_LOCK:
        if _NATIVE_SUBCMD_SUPPORTED.get(key) is False:
            return None
    payload = json.dumps({"paths": list(paths)}, separators=(",", ":"))
    try:
        proc = run_hidden(
            [str(native_bin), "skip-dirs", "--json"],
            input=payload,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except Exception:
        _record_subcmd_status(key, False, "native_exec_error")
        return None
    if proc.returncode != 0:
        _record_subcmd_status(key, False, "native_nonzero_or_empty")
        return None
    parsed, reason = validate_native_output(proc.stdout)
    if parsed is None:
        _record_subcmd_status(key, False, reason or "native_invalid_json")
        return None
    if isinstance(parsed.get("kept"), list) and isinstance(parsed.get("skipped_count"), int):
        _record_subcmd_status(key, True)
        return {
            "kept": [str(p) for p in parsed["kept"]],
            "skipped_count": int(parsed["skipped_count"]),
            "backend": "native",
        }
    _record_subcmd_status(key, False, "native_invalid_schema")
    return None


def filter_paths_batch(
    paths: Sequence[str],
    *,
    repo_root: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    prefer_native: bool = True,
    force_native: bool = False,
) -> dict[str, Any]:
    """Filter relative paths against canonical skip dirs with native S0 fast-path."""
    t0 = time.perf_counter()
    native_available = False
    fallback_reason: str | None = None
    if not prefer_native:
        fallback_reason = "prefer_native_disabled"
    elif not force_native and len(paths) < _NATIVE_SKIP_DIRS_MIN_BATCH:
        fallback_reason = "below_min_batch"
    else:
        native_bin = _resolve_native_bin(repo_root=repo_root, env=env)
        if native_bin is None:
            fallback_reason = "native_unavailable"
        else:
            native_available = True
            native_res = _try_native_filter_paths(native_bin, paths)
            if native_res is not None:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                native_res["elapsed_ms"] = elapsed_ms
                native_res["fallback_reason"] = None
                native_res["native_available"] = True
                return native_res
            fallback_reason = _get_subcmd_reason((str(native_bin), "skip-dirs"))

    kept: list[str] = []
    skipped = 0
    for p in paths:
        if should_skip_rel_path(p):
            skipped += 1
        else:
            kept.append(p)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "kept": kept,
        "skipped_count": skipped,
        "backend": "python",
        "elapsed_ms": elapsed_ms,
        "fallback_reason": fallback_reason,
        "native_available": native_available,
    }


# ---------------------------------------------------------------------------
# Track Q2: `hygiene_fast` diff-hygiene scanner fast-path
# ---------------------------------------------------------------------------


def scan_diff_content_python(path: str, content: str) -> list[dict[str, Any]]:
    """Pure-Python linear-time fallback matching `hygiene_fast.blood` invariants."""
    findings: list[dict[str, Any]] = []
    norm_path = path.replace("\\", "/")
    basename = norm_path.rsplit("/", 1)[-1]
    if basename in _FORBIDDEN_BASENAMES or basename.endswith(".pem") or basename.endswith(".key"):
        findings.append(
            {
                "path": norm_path,
                "line": 1,
                "code": "FORBIDDEN_FILE_NAME",
                "detail": f"Sensitive filename detected: {basename}",
            }
        )
    for lineno, line in enumerate(content.splitlines(), start=1):
        if _LOCAL_USER_PATH_RE.search(line):
            findings.append(
                {
                    "path": norm_path,
                    "line": lineno,
                    "code": "HARDCODED_LOCAL_USER_PATH",
                    "detail": "Hardcoded local user home path detected",
                }
            )
        if _SECRET_TOKEN_RE.search(line):
            findings.append(
                {
                    "path": norm_path,
                    "line": lineno,
                    "code": "SECRET_TOKEN_PATTERN",
                    "detail": "Potential secret token literal detected",
                }
            )
    return findings


def _try_native_hygiene_fast(
    native_bin: Path,
    files: Sequence[dict[str, str]],
    timeout_sec: float = 5.0,
) -> dict[str, Any] | None:
    key = (str(native_bin), "hygiene-fast")
    with _NATIVE_PROBE_LOCK:
        if _NATIVE_SUBCMD_SUPPORTED.get(key) is False:
            return None
    payload = json.dumps({"files": list(files)}, separators=(",", ":"))
    try:
        proc = run_hidden(
            [str(native_bin), "hygiene-fast", "--json"],
            input=payload,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except Exception:
        _record_subcmd_status(key, False, "native_exec_error")
        return None
    if proc.returncode != 0:
        _record_subcmd_status(key, False, "native_nonzero_or_empty")
        return None
    parsed, reason = validate_native_output(proc.stdout)
    if parsed is None:
        _record_subcmd_status(key, False, reason or "native_invalid_json")
        return None
    if isinstance(parsed.get("ok"), bool) and isinstance(parsed.get("findings"), list):
        _record_subcmd_status(key, True)
        parsed["backend"] = "native"
        return parsed
    _record_subcmd_status(key, False, "native_invalid_schema")
    return None


def scan_diff_batch_fast(
    files: Sequence[dict[str, str]],
    *,
    repo_root: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Run Blood S0 `hygiene_fast` diff scanner with zero-overhead Python fallback."""
    t0 = time.perf_counter()
    native_available = False
    fallback_reason: str | None = None
    if not prefer_native:
        fallback_reason = "prefer_native_disabled"
    else:
        native_bin = _resolve_native_bin(repo_root=repo_root, env=env)
        if native_bin is None:
            fallback_reason = "native_unavailable"
        else:
            native_available = True
            native_res = _try_native_hygiene_fast(native_bin, files)
            if native_res is not None:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                native_res["elapsed_ms"] = elapsed_ms
                native_res["fallback_reason"] = None
                native_res["native_available"] = True
                return native_res
            fallback_reason = _get_subcmd_reason((str(native_bin), "hygiene-fast"))

    all_findings: list[dict[str, Any]] = []
    for item in files:
        fpath = str(item.get("path", ""))
        content = str(item.get("content", ""))
        all_findings.extend(scan_diff_content_python(fpath, content))
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "ok": len(all_findings) == 0,
        "files_checked": len(files),
        "findings": all_findings,
        "elapsed_ms": elapsed_ms,
        "backend": "python",
        "fallback_reason": fallback_reason,
        "native_available": native_available,
    }


# ---------------------------------------------------------------------------
# Safe `.ops/.cache` mtime/size-keyed JSON cache helpers
# ---------------------------------------------------------------------------


def ops_cache_path(repo_root: Path, cache_name: str) -> Path:
    """Return ``<repo_root>/.ops/.cache/<cache_name>``."""
    return repo_root / ".ops" / ".cache" / cache_name


def load_ops_cache_json(repo_root: Path, cache_name: str) -> dict[str, Any] | None:
    """Safely load a JSON cache dict from ``.ops/.cache``. Never raises."""
    path = ops_cache_path(repo_root, cache_name)
    try:
        if not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def save_ops_cache_json(repo_root: Path, cache_name: str, payload: dict[str, Any]) -> bool:
    """Atomically write a JSON cache dict to ``.ops/.cache`` if ``.ops`` exists. Never raises."""
    ops_dir = repo_root / ".ops"
    try:
        if not ops_dir.is_dir():
            return False
        cache_dir = ops_dir / ".cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = cache_dir / cache_name
        tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        tmp.replace(target)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Track BH-6C: Verified live Native S0 cutover for `doctor --fast`
# ---------------------------------------------------------------------------


def _run_doctor_python_fallback(
    *,
    reason: str,
    started_at: float,
    binary_path: str | None = None,
    tampered: bool = False,
    python_fallback_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any]
    if python_fallback_fn is not None:
        payload = python_fallback_fn()
    else:
        payload = {"ok": True, "mode": "python_fallback"}
    elapsed_ms = round((time.perf_counter() - started_at) * 1000.0, 3)
    return {
        "ok": bool(payload.get("ok", True)),
        "backend": "python_fallback",
        "native_verified": False,
        "tampered": bool(tampered),
        "binary_path": binary_path,
        "sha256": None,
        "fallback_reason": reason,
        "elapsed_ms": elapsed_ms,
        "payload": payload,
    }


def run_doctor_fast_s0(
    *,
    repo_root: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    prefer_native: bool = True,
    timeout_sec: float = 0.015,
    python_fallback_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute ``doctor --fast`` via SHA-256-verified ``.ops/native`` S0 binary.

    Guarantees clean, fail-open Python fallback with honest receipt metadata
    (``backend="native"`` vs ``backend="python_fallback"`` + exact reason)
    when the binary is missing, tampered, unreadable, times out, or fails.
    """
    t0 = time.perf_counter()
    if not prefer_native:
        return _run_doctor_python_fallback(
            reason="prefer_native_disabled",
            started_at=t0,
            python_fallback_fn=python_fallback_fn,
        )

    explicit_bin: str | None = None
    if env is not None:
        override = str(env.get("FRACTALPUS_NATIVE_BIN", "")).strip()
        if override:
            explicit_bin = override

    ver = resolve_verified_ops_native_binary(repo_root=repo_root, binary_path=explicit_bin)
    bpath_str = ver.get("binary_path")
    if not ver.get("verified"):
        return _run_doctor_python_fallback(
            reason=str(ver.get("reason") or "verification_failed"),
            started_at=t0,
            binary_path=bpath_str,
            tampered=bool(ver.get("tampered")),
            python_fallback_fn=python_fallback_fn,
        )

    try:
        proc = run_hidden(
            [str(bpath_str), "doctor", "--fast", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _run_doctor_python_fallback(
            reason="native_timeout",
            started_at=t0,
            binary_path=bpath_str,
            python_fallback_fn=python_fallback_fn,
        )
    except OSError:
        return _run_doctor_python_fallback(
            reason="native_exec_error",
            started_at=t0,
            binary_path=bpath_str,
            python_fallback_fn=python_fallback_fn,
        )
    except Exception:  # noqa: BLE001 - fail-open to Python oracle
        return _run_doctor_python_fallback(
            reason="native_exec_error",
            started_at=t0,
            binary_path=bpath_str,
            python_fallback_fn=python_fallback_fn,
        )

    if proc.returncode != 0:
        return _run_doctor_python_fallback(
            reason="native_nonzero_exit",
            started_at=t0,
            binary_path=bpath_str,
            python_fallback_fn=python_fallback_fn,
        )

    parsed, parse_reason = validate_native_output(proc.stdout)
    if parsed is None:
        return _run_doctor_python_fallback(
            reason=parse_reason or "native_invalid_json",
            started_at=t0,
            binary_path=bpath_str,
            python_fallback_fn=python_fallback_fn,
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "ok": bool(parsed.get("ok", True)),
        "backend": "native",
        "native_verified": True,
        "tampered": False,
        "binary_path": bpath_str,
        "sha256": ver.get("actual_sha256"),
        "fallback_reason": None,
        "elapsed_ms": elapsed_ms,
        "payload": parsed,
    }


__all__ = [
    "CANONICAL_SKIP_DIRS",
    "clear_fastpath_caches",
    "fastpath_status",
    "filter_paths_batch",
    "is_canonical_skip_dir",
    "load_ops_cache_json",
    "ops_cache_path",
    "prune_dirnames_in_place",
    "run_doctor_fast_s0",
    "save_ops_cache_json",
    "scan_diff_batch_fast",
    "scan_diff_content_python",
    "should_skip_rel_path",
]
