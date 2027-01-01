"""Safe, fail-closed git worktree inspection, garbage collection, and removal.

Pure Python standard library implementation with zero external dependencies.
Supports dry-run by default, explicit kill switch, lock/cooldown coordination,
shift-card and manifest binding protection, and strict non-destructive removal.
"""

from __future__ import annotations

import argparse
import ctypes
import fnmatch
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:  # pragma: no cover - direct-script / python -I -S fallback
    import importlib.util as _importlib_util

    _subproc_utils_path = Path(__file__).resolve().parent / "subprocess_utils.py"
    _loaded_silent_kwargs: Any = None
    if _subproc_utils_path.is_file():
        _subproc_spec = _importlib_util.spec_from_file_location(
            "_fractalpus_subprocess_utils_standalone", _subproc_utils_path
        )
        if _subproc_spec is not None and _subproc_spec.loader is not None:
            _subproc_mod = _importlib_util.module_from_spec(_subproc_spec)
            _subproc_spec.loader.exec_module(_subproc_mod)
            _loaded_silent_kwargs = getattr(
                _subproc_mod, "windows_silent_subprocess_kwargs", None
            )

    def windows_silent_subprocess_kwargs(
        creationflags: int = 0,
        *,
        platform: str | None = None,
    ) -> dict[str, Any]:
        if callable(_loaded_silent_kwargs):
            return _loaded_silent_kwargs(creationflags, platform=platform)
        target_platform = platform if platform is not None else sys.platform
        if target_platform == "win32":
            detached = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
            new_console = int(getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010))
            no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            flags = (int(creationflags) & ~(detached | new_console)) | no_window
            kwargs: dict[str, Any] = {"creationflags": flags}
            if hasattr(subprocess, "STARTUPINFO"):
                si = subprocess.STARTUPINFO()
                si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
                si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
                kwargs["startupinfo"] = si
            return kwargs
        return {"creationflags": int(creationflags)} if creationflags else {}

try:
    from fractalpus import disk_guard as _disk_guard
except Exception:
    try:
        from . import disk_guard as _disk_guard  # type: ignore[no-redef]
    except Exception:
        try:
            import disk_guard as _disk_guard  # type: ignore[import-not-found,no-redef]
        except Exception:
            _disk_guard = None  # type: ignore[assignment]

SCHEMA_VERSION = "1.0"
CANONICAL_WORKTREE_ROOT = ".ops/worktrees"
LEGACY_WORKTREE_ROOTS = ("worktrees", ".worktrees")
DEFAULT_STALE_HOURS = 24.0
DEFAULT_COOLDOWN_MINUTES = 60
DEFAULT_PROTECT_GLOBS = ("release-*", "*race*")
TERMINAL_SHIFT_STATUSES = frozenset(
    {"retired", "completed", "archived", "failed", "cancelled", "done"}
)
KILL_SWITCH_ENV = "FRACTALPUS_DISABLE_AUTO_WT_GC"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BAD_ARGS = 2
EXIT_SKIPPED = 3

_DISPOSABLE_CACHE_SEGMENTS = frozenset(
    {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)
_LOCK_FILENAME = "fractalpus-worktree-gc.lock"
_COOLDOWN_FILENAME = "fractalpus-worktree-gc-cooldown.json"
_STALE_CORRUPT_LOCK_AGE_S = 1800.0
_NON_RETRYABLE_STDERR_TOKENS = (
    "dirty",
    "modified",
    "untracked",
    "is locked",
    "locked working tree",
    "contains modified",
    "contains untracked",
)
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_WORKTREE_DIFF_S0_BIN_NAMES = ("worktree_diff_s0.exe", "worktree_diff_s0")
_DIFF_GATE_ORDER = ("python", "blood", "rust", "ts", "docs", "workflow")


def find_worktree_diff_s0_binary(repo_root: Path | str | None = None) -> Path | None:
    """Locate the native ``worktree_diff_s0`` Blood S0 binary if built."""
    root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[1]
    )
    target_dir = root / "fractalpus-native" / "worktree_diff_s0" / "target"
    for name in _WORKTREE_DIFF_S0_BIN_NAMES:
        candidate = target_dir / name
        if candidate.is_file():
            return candidate
    return None


def _run_worktree_diff_s0(
    subcommand: str,
    stdin_text: str,
    *,
    repo_root: Path | str | None = None,
    use_native: bool = True,
    timeout_s: float = 5.0,
) -> dict[str, Any] | None:
    if not use_native:
        return None
    bin_path = find_worktree_diff_s0_binary(repo_root)
    if bin_path is None:
        return None
    try:
        proc = subprocess.run(
            [os.fspath(bin_path), subcommand],
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            if isinstance(data, dict) and data.get("ok") is True:
                return data
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError):
        return None
    return None


def classify_worktree_s0(
    *,
    path: str = "",
    is_main: bool = False,
    is_current: bool = False,
    is_locked: bool = False,
    is_dirty: bool = False,
    is_shift_bound: bool = False,
    is_manifest_bound: bool = False,
    is_active_pool: bool = False,
    matches_protect_glob: bool = False,
    age_hours: float | None = None,
    stale_hours: float = DEFAULT_STALE_HOURS,
    has_ambiguity: bool = False,
    repo_root: Path | str | None = None,
    use_native: bool = True,
) -> dict[str, Any]:
    """Classify worktree prune safety via Blood S0 accelerator with 100% parity Python fallback."""
    payload = {
        "path": str(path),
        "is_main": bool(is_main),
        "is_current": bool(is_current),
        "is_locked": bool(is_locked),
        "is_dirty": bool(is_dirty),
        "is_shift_bound": bool(is_shift_bound),
        "is_manifest_bound": bool(is_manifest_bound),
        "is_active_pool": bool(is_active_pool),
        "matches_protect_glob": bool(matches_protect_glob),
        "age_hours": float(age_hours) if age_hours is not None else 0.0,
        "stale_hours": float(stale_hours),
        "has_ambiguity": bool(has_ambiguity),
    }
    native = _run_worktree_diff_s0(
        "classify-worktree",
        json.dumps(payload),
        repo_root=repo_root,
        use_native=use_native,
    )
    if native is not None and isinstance(native.get("reasons"), list):
        return {
            "ok": True,
            "safe_to_prune": bool(native.get("safe_to_prune", False)),
            "protected": bool(native.get("protected", True)),
            "reasons": [str(r) for r in native["reasons"]],
        }

    reasons: list[str] = []
    if is_main:
        reasons.append("main_worktree")
    if is_current:
        reasons.append("current_worktree")
    if is_locked:
        reasons.append("locked_worktree")
    if is_dirty:
        reasons.append("dirty_worktree")
    if is_shift_bound:
        reasons.append("active_shift_bound")
    if is_manifest_bound:
        reasons.append("manifest_bound")
    if is_active_pool:
        reasons.append("active_pool_lane")
    if matches_protect_glob:
        reasons.append("protected_glob")
    if has_ambiguity:
        reasons.append("ambiguous_state_fail_closed")
    effective_age = float(age_hours) if age_hours is not None else 0.0
    if effective_age < float(stale_hours):
        reasons.append("below_stale_threshold")
    protected = len(reasons) > 0
    return {
        "ok": True,
        "safe_to_prune": not protected,
        "protected": protected,
        "reasons": reasons,
    }


def classify_lockfile_s0(
    *,
    exists: bool = False,
    corrupt: bool = False,
    pid: int = 0,
    pid_alive: bool = False,
    age_seconds: float = 0.0,
    stale_threshold_seconds: float = _STALE_CORRUPT_LOCK_AGE_S,
    repo_root: Path | str | None = None,
    use_native: bool = True,
) -> dict[str, Any]:
    """Classify lockfile staleness via Blood S0 accelerator with 100% parity Python fallback."""
    payload = {
        "exists": bool(exists),
        "corrupt": bool(corrupt),
        "pid": int(pid),
        "pid_alive": bool(pid_alive),
        "age_seconds": float(age_seconds),
        "stale_threshold_seconds": float(stale_threshold_seconds),
    }
    native = _run_worktree_diff_s0(
        "classify-lockfile",
        json.dumps(payload),
        repo_root=repo_root,
        use_native=use_native,
    )
    if native is not None and isinstance(native.get("status"), str):
        return {
            "ok": True,
            "status": str(native["status"]),
            "stale": bool(native.get("stale", False)),
            "reason": str(native.get("reason", "")),
        }

    if not exists:
        return {"ok": True, "status": "absent", "stale": False, "reason": "lockfile_absent"}
    if corrupt:
        if float(age_seconds) > float(stale_threshold_seconds):
            return {
                "ok": True,
                "status": "stale",
                "stale": True,
                "reason": "corrupt_lock_expired",
            }
        return {
            "ok": True,
            "status": "active",
            "stale": False,
            "reason": "corrupt_lock_recent_fail_closed",
        }
    if int(pid) > 0:
        if pid_alive:
            return {"ok": True, "status": "active", "stale": False, "reason": "pid_alive"}
        return {"ok": True, "status": "stale", "stale": True, "reason": "dead_pid"}
    if float(age_seconds) > float(stale_threshold_seconds):
        return {"ok": True, "status": "stale", "stale": True, "reason": "no_pid_expired"}
    return {
        "ok": True,
        "status": "active",
        "stale": False,
        "reason": "no_pid_recent_fail_closed",
    }


def parse_porcelain_s0(
    porcelain_text: str,
    *,
    repo_root: Path | str | None = None,
    use_native: bool = True,
) -> dict[str, Any]:
    """Parse ``git status --porcelain`` output via Blood S0 accelerator with 100% parity fallback."""
    native = _run_worktree_diff_s0(
        "parse-porcelain",
        porcelain_text,
        repo_root=repo_root,
        use_native=use_native,
    )
    if native is not None and "total_entries" in native:
        return {
            "ok": True,
            "dirty": bool(native.get("dirty", False)),
            "staged_count": int(native.get("staged_count", 0)),
            "modified_count": int(native.get("modified_count", 0)),
            "untracked_count": int(native.get("untracked_count", 0)),
            "conflict_count": int(native.get("conflict_count", 0)),
            "total_entries": int(native.get("total_entries", 0)),
        }

    staged_count = 0
    modified_count = 0
    untracked_count = 0
    conflict_count = 0
    total_entries = 0
    for line in porcelain_text.splitlines():
        if not line:
            continue
        if line.startswith("!! "):
            continue
        total_entries += 1
        if len(line) < 2:
            modified_count += 1
            continue
        x, y = line[0], line[1]
        if x == "?" and y == "?":
            untracked_count += 1
            continue
        if x == "U" or y == "U" or (x, y) in {("A", "A"), ("D", "D")}:
            conflict_count += 1
            continue
        if x != " ":
            staged_count += 1
        if y != " ":
            modified_count += 1
    return {
        "ok": True,
        "dirty": total_entries > 0,
        "staged_count": staged_count,
        "modified_count": modified_count,
        "untracked_count": untracked_count,
        "conflict_count": conflict_count,
        "total_entries": total_entries,
    }


def select_diff_gates_s0(
    changed_paths: Sequence[str],
    *,
    repo_root: Path | str | None = None,
    use_native: bool = True,
) -> dict[str, Any]:
    """Select diff-scoped verification gates via Blood S0 accelerator with 100% parity fallback."""
    normalized = [str(p).strip() for p in changed_paths if str(p).strip()]
    native = _run_worktree_diff_s0(
        "select-gates",
        "\n".join(normalized),
        repo_root=repo_root,
        use_native=use_native,
    )
    if native is not None and isinstance(native.get("gates"), list):
        return {
            "ok": True,
            "gates": [str(g) for g in native["gates"]],
            "file_count": int(native.get("file_count", len(normalized))),
        }

    found: set[str] = set()
    for raw in normalized:
        p = raw.replace("\\", "/").lower()
        name = p.rsplit("/", 1)[-1]
        if p.startswith(".github/workflows/") or p.endswith((".yml", ".yaml")):
            found.add("workflow")
        if p.endswith(".py") or name in {"pyproject.toml", "pytest.ini", "requirements.txt"}:
            found.add("python")
        if p.endswith(".bld"):
            found.add("blood")
        if p.endswith(".rs") or name in {"cargo.toml", "cargo.lock"}:
            found.add("rust")
        if p.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")) or name in {
            "package.json",
            "tsconfig.json",
        }:
            found.add("ts")
        if p.endswith((".md", ".rst", ".txt")) or p.startswith("docs/"):
            found.add("docs")
    gates = [g for g in _DIFF_GATE_ORDER if g in found]
    return {
        "ok": True,
        "gates": gates,
        "file_count": len(normalized),
    }

# Resolved dir -> {filepath: (mtime_ns, size, parsed_record)}
_SHIFT_CARD_CACHE: dict[str, dict[str, tuple[int, int, dict[str, Any]]]] = {}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _kill_switch_active() -> bool:
    return str(os.environ.get(KILL_SWITCH_ENV, "")).strip() == "1"


def _run_git(
    args: list[str], *, cwd: str | Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a git command without mutating git config."""
    cmd = ["git", *args]
    try:
        return subprocess.run(
            cmd,
            cwd=os.fspath(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, returncode=127, stdout="", stderr=str(exc))


def _norm_path(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(os.fspath(path)))


def _is_under_root(candidate: str | Path, root: str | Path) -> bool:
    try:
        cand_norm = _norm_path(candidate)
        root_norm = _norm_path(root)
        return os.path.commonpath([cand_norm, root_norm]) == root_norm
    except ValueError:
        return False


def _is_strictly_under(candidate: str | Path, root: str | Path) -> bool:
    cand_norm = _norm_path(candidate)
    root_norm = _norm_path(root)
    return cand_norm != root_norm and _is_under_root(cand_norm, root_norm)


def resolve_canonical_worktree_root(repo_root: str | Path) -> Path:
    """Return the canonical worktree root directory under ``repo_root``."""
    return Path(repo_root).resolve() / ".ops" / "worktrees"


def resolve_worktree_path(repo_root: str | Path, name: str) -> Path:
    """Resolve a named worktree path under the canonical worktree root."""
    return resolve_canonical_worktree_root(repo_root) / name


def classify_worktree_root_kind(path: str | Path, repo_root: str | Path) -> str:
    """Classify a worktree path as ``canonical``, ``legacy``, or ``external``."""
    repo_base = Path(repo_root).resolve()
    if _is_strictly_under(path, resolve_canonical_worktree_root(repo_base)):
        return "canonical"
    for legacy_root in LEGACY_WORKTREE_ROOTS:
        if _is_strictly_under(path, repo_base / legacy_root):
            return "legacy"
    return "external"


def is_managed_worktree_path(path: str | Path, repo_root: str | Path) -> bool:
    """Return True when ``path`` is under the canonical or a legacy worktree root."""
    return classify_worktree_root_kind(path, repo_root) in {"canonical", "legacy"}


def _is_disposable_cache_path(rel_path: str) -> bool:
    normalized = rel_path.replace("\\", "/").strip()
    if not normalized:
        return False
    if normalized.lower().endswith(".pyc"):
        return True
    parts = [p for p in normalized.split("/") if p and p != "."]
    return any(part in _DISPOSABLE_CACHE_SEGMENTS for part in parts)


def _is_pid_alive(pid: int) -> bool:
    """OS-safe read-only PID liveness probe. Never signals termination."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = getattr(getattr(ctypes, "windll", None), "kernel32", None)
        if kernel32 is None:
            return True
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error() if hasattr(ctypes, "get_last_error") else 0
            try:
                err = kernel32.GetLastError()
            except Exception:
                pass
            if err == _ERROR_ACCESS_DENIED:
                return True
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return True
            return exit_code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False
    return True


def _is_reparse_or_symlink(path: str | Path) -> bool:
    raw = os.fspath(path)
    if os.path.islink(raw):
        return True
    if os.path.lexists(raw):
        try:
            st = os.lstat(raw)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return True
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
            return True
    return False


def is_smartscripts_junction(wt_path: str | Path) -> bool:
    """Return True if ``<wt_path>/.ops/smartscripts`` is a symlink or NTFS junction."""
    return _is_reparse_or_symlink(Path(wt_path) / ".ops" / "smartscripts")


def guard_worktree_smartscripts_junction(
    wt_path: str | Path,
    *,
    unlink: bool = False,
) -> dict[str, Any]:
    """Guard against Windows NTFS junctions / symlinks on ``.ops/smartscripts``.

    Prevents ``git worktree remove`` from traversing a junction into the primary
    SmartScripts store. When ``unlink=True``, safely unlinks ONLY the reparse
    point via ``os.rmdir`` (or ``os.unlink`` for file symlinks) — never
    recursively deleting target contents.
    """
    junction_path = Path(wt_path) / ".ops" / "smartscripts"
    if not _is_reparse_or_symlink(junction_path):
        return {
            "safe": True,
            "is_junction": False,
            "unlinked": False,
            "path": os.fspath(junction_path),
            "reason": "no_junction",
        }
    if not unlink:
        return {
            "safe": False,
            "is_junction": True,
            "unlinked": False,
            "path": os.fspath(junction_path),
            "reason": (
                f"refusing worktree removal: {junction_path} is a symlink or NTFS junction; "
                "unlink it safely before removing the worktree to protect the primary store"
            ),
        }
    try:
        try:
            os.rmdir(junction_path)
        except NotADirectoryError:
            os.unlink(junction_path)
        return {
            "safe": True,
            "is_junction": True,
            "unlinked": True,
            "path": os.fspath(junction_path),
            "reason": "junction_unlinked_safely",
        }
    except OSError as exc:
        return {
            "safe": False,
            "is_junction": True,
            "unlinked": False,
            "path": os.fspath(junction_path),
            "reason": f"failed to unlink junction {junction_path}: {exc}",
        }


def _parse_worktree_porcelain(output: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            if current is not None:
                records.append(current)
                current = None
            continue
        if line.startswith("worktree "):
            if current is not None:
                records.append(current)
            wt_path = line[len("worktree ") :].strip()
            current = {
                "path": wt_path,
                "head": "",
                "branch": None,
                "detached": False,
                "bare": False,
                "locked": False,
                "locked_reason": None,
                "prunable": False,
                "prunable_reason": None,
            }
            continue
        if current is None:
            continue
        if line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            if ref.startswith("refs/heads/"):
                current["branch"] = ref[len("refs/heads/") :]
            else:
                current["branch"] = ref
        elif line == "detached":
            current["detached"] = True
        elif line == "bare":
            current["bare"] = True
        elif line == "locked":
            current["locked"] = True
        elif line.startswith("locked "):
            current["locked"] = True
            current["locked_reason"] = line[len("locked ") :].strip()
        elif line == "prunable":
            current["prunable"] = True
        elif line.startswith("prunable "):
            current["prunable"] = True
            current["prunable_reason"] = line[len("prunable ") :].strip()
    if current is not None:
        records.append(current)
    return records


def _is_dirty_entry(entry: dict[str, Any]) -> bool:
    code = str(entry.get("reason_code", "") or "").lower()
    reason = str(entry.get("reason", "") or "").lower()
    return "dirty" in code or "dirty" in reason


def _filter_stale_only(result: dict[str, Any]) -> dict[str, Any]:
    filtered = dict(result)
    skipped = result.get("skipped", [])
    if isinstance(skipped, list):
        filtered["skipped"] = [
            item
            for item in skipped
            if not (isinstance(item, dict) and _is_dirty_entry(item))
        ]
    return filtered


def _format_stale_only(result: dict[str, Any]) -> str:
    dry_run = bool(result.get("dry_run", True))
    mode = "DRY-RUN" if dry_run else "GC"
    if dry_run and "candidates" in result:
        raw_removable = result.get("candidates", [])
    else:
        raw_removable = result.get("removed", [])
    removable_paths: list[str] = []
    for item in raw_removable or []:
        if isinstance(item, dict):
            removable_paths.append(str(item.get("path", "")))
        else:
            removable_paths.append(str(item))
    filtered = _filter_stale_only(result)
    stale_items = filtered.get("skipped", []) or []
    lines = [f"[{mode}] removable={len(removable_paths)} stale={len(stale_items)}"]
    for path in removable_paths:
        lines.append(f"  removable: {path}")
    for item in stale_items:
        if isinstance(item, dict):
            path = str(item.get("path", ""))
            reason = str(item.get("reason") or item.get("reason_code") or "stale")
            lines.append(f"  stale: {path} ({reason})")
        else:
            lines.append(f"  stale: {item}")
    return "\n".join(lines)


def _build_summary_payload(result: dict[str, Any]) -> dict[str, Any]:
    dry_run = bool(result.get("dry_run", True))
    mode = "DRY-RUN" if dry_run else "GC"
    if dry_run and "candidates" in result:
        clean_count = len(result.get("candidates", []) or [])
    else:
        clean_count = len(result.get("removed", []) or [])
    skipped = result.get("skipped", []) or []
    dirty_count = 0
    stale_count = 0
    for item in skipped:
        if isinstance(item, dict) and _is_dirty_entry(item):
            dirty_count += 1
        else:
            stale_count += 1
    errors_val = result.get("errors", [])
    error_count = len(errors_val) if isinstance(errors_val, list) else int(errors_val or 0)
    return {
        "mode": mode,
        "ok": bool(result.get("ok", False)),
        "clean": clean_count,
        "stale": stale_count,
        "dirty": dirty_count,
        "reclaimable": clean_count,
        "errors": error_count,
    }


def _format_summary(result: dict[str, Any]) -> str:
    payload = _build_summary_payload(result)
    return (
        f"[{payload['mode']}] clean={payload['clean']} stale={payload['stale']} "
        f"dirty={payload['dirty']} reclaimable={payload['reclaimable']} "
        f"errors={payload['errors']}"
    )


format_summary = _format_summary


def _unquote_git_path(token: str) -> str:
    text = token.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        inner = text[1:-1]
        inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner
    return text


def _extract_status_paths(line: str) -> list[str]:
    if len(line) < 4:
        return []
    rest = line[3:]
    if " -> " in rest:
        left, right = rest.split(" -> ", 1)
        return [_unquote_git_path(left), _unquote_git_path(right)]
    return [_unquote_git_path(rest)]


def _resolve_git_common_dir(repo_path: Path) -> Path:
    proc = _run_git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=repo_path)
    if proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip())
    return repo_path / ".git"


def _resolve_remote_ref(repo_path: Path, base_ref: str) -> str | None:
    ref = base_ref.strip()
    if not ref:
        return None
    candidates = [ref]
    if not ref.startswith("refs/"):
        candidates.insert(0, f"refs/remotes/{ref}")
    for cand in candidates:
        proc = _run_git(["rev-parse", "--verify", "--quiet", cand], cwd=repo_path)
        if proc.returncode == 0 and proc.stdout.strip():
            return cand
    return None


def _is_card_active(data: dict[str, Any]) -> bool:
    if data.get("active") is True:
        return True
    if data.get("retired") is True:
        return False
    status = str(data.get("status") or "").strip().lower()
    if status in TERMINAL_SHIFT_STATUSES:
        return False
    return True


def _add_binding_path(target: set[str], value: Any, base_dir: Path | None = None) -> None:
    if not isinstance(value, str) or not value.strip():
        return
    p = Path(value.strip())
    if not p.is_absolute() and base_dir is not None:
        p = base_dir / p
    target.add(_norm_path(p))


def _extract_manifest_bindings(
    data: Any,
    *,
    source_path: Path,
    active_paths: set[str],
    active_branches: set[str],
) -> None:
    base_dir = source_path.parent
    if isinstance(data, dict):
        if _is_card_active(data):
            for key in ("workspace_root", "worktree_path", "path"):
                _add_binding_path(active_paths, data.get(key), base_dir)
            branch = data.get("branch")
            if isinstance(branch, str) and branch.strip():
                active_branches.add(branch.strip().lower())
        for list_key in ("entries", "children", "workers", "worktrees", "lanes", "shifts"):
            items = data.get(list_key)
            if isinstance(items, list):
                for item in items:
                    _extract_manifest_bindings(
                        item,
                        source_path=source_path,
                        active_paths=active_paths,
                        active_branches=active_branches,
                    )
    elif isinstance(data, list):
        for item in data:
            _extract_manifest_bindings(
                item,
                source_path=source_path,
                active_paths=active_paths,
                active_branches=active_branches,
            )


def _discover_shifts_dirs(repo_path: Path, shifts_dirs: list[str | Path] | None) -> list[Path]:
    if shifts_dirs is not None:
        return [Path(p) for p in shifts_dirs]
    candidates = [
        repo_path / ".ops" / "shifts",
        repo_path.parent / f"{repo_path.name}-ops" / "shifts",
    ]
    return [c for c in candidates if c.is_dir()]


def _load_bindings(
    repo_path: Path,
    *,
    manifests: list[str | Path] | None = None,
    shifts_dirs: list[str | Path] | None = None,
) -> dict[str, Any]:
    shift_paths: set[str] = set()
    shift_branches: set[str] = set()
    manifest_paths: set[str] = set()
    manifest_branches: set[str] = set()
    corrupt_errors: list[str] = []
    explicit_manifest_error: str | None = None

    for raw_m in manifests or []:
        m_path = Path(raw_m)
        if not m_path.is_file():
            msg = f"explicit manifest missing or unreadable: {m_path}"
            corrupt_errors.append(msg)
            if explicit_manifest_error is None:
                explicit_manifest_error = msg
            continue
        try:
            data = json.loads(m_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            msg = f"explicit manifest corrupt JSON ({m_path}): {exc}"
            corrupt_errors.append(msg)
            if explicit_manifest_error is None:
                explicit_manifest_error = msg
            continue
        _extract_manifest_bindings(
            data,
            source_path=m_path,
            active_paths=manifest_paths,
            active_branches=manifest_branches,
        )

    for s_dir in _discover_shifts_dirs(repo_path, shifts_dirs):
        if not s_dir.is_dir():
            continue
        dir_key = _norm_path(s_dir)
        cache_for_dir = _SHIFT_CARD_CACHE.setdefault(dir_key, {})
        seen_files: set[str] = set()

        for root, _dirs, files in os.walk(s_dir):
            for fname in files:
                if not fname.lower().endswith(".json"):
                    continue
                fpath = Path(root) / fname
                fkey = os.fspath(fpath)
                seen_files.add(fkey)
                try:
                    st = os.stat(fpath)
                except OSError as exc:
                    corrupt_errors.append(f"unreadable shift card ({fpath}): {exc}")
                    continue

                cached = cache_for_dir.get(fkey)
                if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                    card_data = cached[2]
                else:
                    try:
                        parsed = json.loads(fpath.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError, ValueError) as exc:
                        corrupt_errors.append(f"corrupt shift card JSON ({fpath}): {exc}")
                        continue
                    if not isinstance(parsed, dict):
                        corrupt_errors.append(f"shift card is not a JSON object ({fpath})")
                        continue
                    card_data = parsed
                    cache_for_dir[fkey] = (st.st_mtime_ns, st.st_size, card_data)

                if not _is_card_active(card_data):
                    continue
                for key in ("workspace_root", "worktree_path", "worktree"):
                    _add_binding_path(shift_paths, card_data.get(key), fpath.parent)
                branch = card_data.get("branch")
                if isinstance(branch, str) and branch.strip():
                    shift_branches.add(branch.strip().lower())

                child_manifest = card_data.get("child_manifest")
                if isinstance(child_manifest, str) and child_manifest.strip():
                    cm_path = Path(child_manifest.strip())
                    if not cm_path.is_absolute():
                        cm_path = fpath.parent / cm_path
                    if cm_path.is_file():
                        try:
                            cm_data = json.loads(cm_path.read_text(encoding="utf-8"))
                        except (OSError, json.JSONDecodeError, ValueError) as exc:
                            corrupt_errors.append(
                                f"corrupt child_manifest JSON ({cm_path}): {exc}"
                            )
                            continue
                        _extract_manifest_bindings(
                            cm_data,
                            source_path=cm_path,
                            active_paths=manifest_paths,
                            active_branches=manifest_branches,
                        )

        stale_keys = [k for k in cache_for_dir if k not in seen_files]
        for k in stale_keys:
            cache_for_dir.pop(k, None)

    return {
        "shift_paths": shift_paths,
        "shift_branches": shift_branches,
        "manifest_paths": manifest_paths,
        "manifest_branches": manifest_branches,
        "corrupt_errors": corrupt_errors,
        "explicit_manifest_error": explicit_manifest_error,
    }


def _extract_pid_from_file(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not raw:
        return None
    if raw.isdigit():
        val = int(raw)
        return val if val > 0 else None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        match = re.search(r"\b(\d{1,10})\b", raw)
        if match:
            val = int(match.group(1))
            return val if val > 0 else None
        return None
    if isinstance(data, dict):
        pid_val = data.get("pid")
        if isinstance(pid_val, int) and pid_val > 0:
            return pid_val
        if isinstance(pid_val, str) and pid_val.strip().isdigit():
            val = int(pid_val.strip())
            return val if val > 0 else None
    return None


def _is_commit_merged_into(repo_path: Path, head: str, base_ref: str) -> bool:
    if not head or not base_ref:
        return False
    anc = _run_git(["merge-base", "--is-ancestor", head, base_ref], cwd=repo_path)
    if anc.returncode == 0:
        return True
    cherry = _run_git(["cherry", base_ref, head], cwd=repo_path)
    if cherry.returncode == 0:
        lines = [ln.strip() for ln in cherry.stdout.splitlines() if ln.strip()]
        if lines and all(ln.startswith("-") for ln in lines):
            return True
    base_tree = _run_git(["rev-parse", f"{base_ref}^{{tree}}"], cwd=repo_path)
    if base_tree.returncode == 0 and base_tree.stdout.strip():
        mt = _run_git(["merge-tree", "--write-tree", base_ref, head], cwd=repo_path)
        if mt.returncode == 0:
            first_line = next((ln.strip() for ln in mt.stdout.splitlines() if ln.strip()), "")
            if first_line and first_line == base_tree.stdout.strip():
                return True
    return False


def _has_active_owner_or_lock(wt_path: Path) -> bool:
    for rel in (".worktree.lock", "owner.json", ".ops/owner.json"):
        if (wt_path / rel).exists():
            return True
    locks_dir = wt_path / ".ops" / "locks"
    if locks_dir.is_dir():
        try:
            if any(locks_dir.glob("*.lock")):
                return True
        except OSError:
            return True
    return False


def _has_live_pid_in_ops(wt_path: Path) -> int | None:
    ops_dir = wt_path / ".ops"
    if not ops_dir.is_dir():
        return None
    for root, _dirs, files in os.walk(ops_dir):
        for fname in files:
            low = fname.lower()
            if not (low.endswith(".pid") or low.endswith(".lock")):
                continue
            pid = _extract_pid_from_file(Path(root) / fname)
            if pid is not None and _is_pid_alive(pid):
                return pid
    return None


def _worktree_age_hours(wt_path: Path, now_epoch: float) -> float | None:
    mtimes: list[float] = []
    for candidate in (wt_path, wt_path / ".git"):
        try:
            st = os.stat(candidate)
            mtimes.append(st.st_mtime)
        except OSError:
            continue
    if not mtimes:
        return None
    newest = max(mtimes)
    return max(0.0, (now_epoch - newest) / 3600.0)


def _matches_protect_glob(
    wt_path: Path, branch: str | None, patterns: tuple[str, ...]
) -> str | None:
    name_l = wt_path.name.lower()
    posix_l = wt_path.as_posix().lower()
    branch_l = (branch or "").lower()
    for pat in patterns:
        pat_l = pat.lower()
        if fnmatch.fnmatch(name_l, pat_l) or fnmatch.fnmatch(posix_l, pat_l):
            return pat
        if branch_l and fnmatch.fnmatch(branch_l, pat_l):
            return pat
    return None


def _acquire_lock(lock_path: Path) -> tuple[bool, str]:
    payload = json.dumps(
        {
            "pid": os.getpid(),
            "timestamp_utc": _utc_now_iso(),
            "epoch": time.time(),
            "host": socket.gethostname(),
        },
        sort_keys=True,
    )
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(2):
        try:
            fd = os.open(os.fspath(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if attempt >= 1:
                return False, "skipped_locked"
            stale = False
            try:
                raw = lock_path.read_text(encoding="utf-8", errors="replace")
                data = json.loads(raw)
                pid = int(data.get("pid", 0))
                age = max(0.0, time.time() - os.stat(lock_path).st_mtime)
                lf_state = classify_lockfile_s0(
                    exists=True,
                    corrupt=False,
                    pid=pid,
                    pid_alive=(pid > 0 and _is_pid_alive(pid)),
                    age_seconds=age,
                    stale_threshold_seconds=_STALE_CORRUPT_LOCK_AGE_S,
                )
                stale = bool(lf_state["stale"])
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                try:
                    age = max(0.0, time.time() - os.stat(lock_path).st_mtime)
                    lf_state = classify_lockfile_s0(
                        exists=True,
                        corrupt=True,
                        pid=0,
                        pid_alive=False,
                        age_seconds=age,
                        stale_threshold_seconds=_STALE_CORRUPT_LOCK_AGE_S,
                    )
                    stale = bool(lf_state["stale"])
                except OSError:
                    stale = False
            if not stale:
                return False, "skipped_locked"
            try:
                lock_path.unlink()
            except OSError:
                return False, "skipped_locked"
            continue
        except OSError:
            return False, "lock_error"
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
        except OSError:
            return False, "lock_error"
        return True, "stale_recovered" if attempt == 1 else "acquired"
    return False, "skipped_locked"


def _release_lock(lock_path: Path) -> None:
    try:
        raw = lock_path.read_text(encoding="utf-8", errors="replace")
        data = json.loads(raw)
        if int(data.get("pid", -1)) == os.getpid():
            lock_path.unlink()
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return


def _check_cooldown(cooldown_path: Path, cooldown_minutes: int, now_epoch: float) -> bool:
    if cooldown_minutes <= 0 or not cooldown_path.is_file():
        return False
    try:
        data = json.loads(cooldown_path.read_text(encoding="utf-8"))
        last_epoch = float(data.get("last_apply_epoch", 0.0))
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return False
    return (now_epoch - last_epoch) < (cooldown_minutes * 60.0)


def _write_cooldown(cooldown_path: Path, now_epoch: float) -> None:
    cooldown_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"last_apply_epoch": now_epoch, "timestamp_utc": _utc_now_iso()},
        sort_keys=True,
    )
    fd, tmp_name = tempfile.mkstemp(prefix=".wt-gc-cooldown-", dir=os.fspath(cooldown_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, cooldown_path)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def _evaluate_worktree_safety(
    rec: dict[str, Any],
    *,
    idx: int,
    all_records: list[dict[str, Any]],
    repo_path: Path,
    remote_ref: str | None,
    protect_patterns: tuple[str, ...],
    bindings: dict[str, Any],
    dry_run: bool,
    skip_pid_probe: bool,
    cwd_path: Path,
) -> tuple[str | None, str | None]:
    wt_raw = str(rec.get("path", ""))
    wt_path = Path(wt_raw)
    wt_norm = _norm_path(wt_path)
    repo_norm = _norm_path(repo_path)
    branch = rec.get("branch")
    head = str(rec.get("head") or "")
    detached = bool(rec.get("detached"))

    if idx == 0 or wt_norm == repo_norm:
        return "protected_main", "primary repository worktree"
    if rec.get("bare"):
        return "bare_repo", "bare repository entry"
    if rec.get("locked"):
        return "worktree_locked", str(rec.get("locked_reason") or "worktree is locked")
    if _is_reparse_or_symlink(wt_path):
        return "symlink_or_reparse", "worktree path is a symlink or reparse point"
    ss_guard = guard_worktree_smartscripts_junction(wt_path, unlink=False)
    if not ss_guard["safe"]:
        return "smartscripts_junction", ss_guard["reason"]
    if _is_under_root(cwd_path, wt_path):
        return "protected_cwd", "current working directory is inside worktree"

    for other in all_records:
        other_path = str(other.get("path", ""))
        if not other_path:
            continue
        if _is_strictly_under(other_path, wt_path):
            return "nested_worktree", f"nested worktree present: {other_path}"

    if not dry_run and bindings.get("corrupt_errors"):
        return "corrupt_binding_metadata", bindings["corrupt_errors"][0]

    matched_glob = _matches_protect_glob(wt_path, branch, protect_patterns)
    if matched_glob is not None:
        return "protected_glob", f"matched protect glob '{matched_glob}'"

    if wt_norm in bindings.get("manifest_paths", set()):
        return "active_manifest_binding", "protected by active manifest binding"
    if branch and branch.lower() in bindings.get("manifest_branches", set()):
        return "active_manifest_binding", f"branch '{branch}' protected by manifest binding"

    if wt_norm in bindings.get("shift_paths", set()):
        return "active_shift_binding", "protected by active shift card binding"
    if branch and branch.lower() in bindings.get("shift_branches", set()):
        return "active_shift_binding", f"branch '{branch}' protected by shift card binding"

    if not wt_path.exists():
        return "missing_path", "worktree directory does not exist on disk"

    if _has_active_owner_or_lock(wt_path):
        return "active_owner_or_lock", "worktree has an active owner or lock marker"

    if not skip_pid_probe:
        live_pid = _has_live_pid_in_ops(wt_path)
        if live_pid is not None:
            return "live_pid_active", f"active PID {live_pid} detected in .ops"

    status_proc = _run_git(
        ["status", "--porcelain=v1", "-uall", "--ignored=matching"],
        cwd=wt_path,
    )
    if status_proc.returncode != 0:
        return "git_status_failed", status_proc.stderr.strip() or "git status failed"
    porcelain_summary = parse_porcelain_s0(status_proc.stdout, repo_root=repo_path)
    if porcelain_summary["dirty"]:
        for line in status_proc.stdout.splitlines():
            if not line or line.startswith("!! "):
                continue
            return "dirty_tree", f"worktree has uncommitted or untracked changes: {line.strip()}"
        return "dirty_tree", "worktree has uncommitted or untracked changes"
    for line in status_proc.stdout.splitlines():
        if not line or not line.startswith("!! "):
            continue
        paths = _extract_status_paths(line)
        if paths and all(_is_disposable_cache_path(p) for p in paths):
            continue
        return "dirty_tree", f"non-disposable ignored file: {line[3:].strip()}"

    if not remote_ref:
        return "base_ref_missing", "remote-tracking base_ref not found"

    if detached:
        if not head:
            return "detached_unique_sha", "detached worktree has no HEAD commit"
        contains = _run_git(["branch", "-r", "--contains", head], cwd=repo_path)
        if contains.returncode != 0 or not contains.stdout.strip():
            return "detached_unique_sha", f"detached HEAD {head[:12]} not reachable from any remote branch"
        anc = _run_git(["merge-base", "--is-ancestor", head, remote_ref], cwd=repo_path)
        if anc.returncode != 0:
            return "unmerged", f"detached HEAD {head[:12]} is not an ancestor of {remote_ref}"
    else:
        upstream_proc = _run_git(["rev-parse", "--abbrev-ref", "@{u}"], cwd=wt_path)
        has_upstream = upstream_proc.returncode == 0 and bool(upstream_proc.stdout.strip())
        if has_upstream:
            ahead_proc = _run_git(["rev-list", "--count", "@{u}..HEAD"], cwd=wt_path)
            if ahead_proc.returncode == 0:
                try:
                    ahead = int(ahead_proc.stdout.strip())
                except ValueError:
                    ahead = 1
                if ahead > 0:
                    return "unpushed_commits", f"{ahead} unpushed commit(s) ahead of upstream"
            else:
                return "unpushed_commits", "failed to compute commits ahead of upstream"

        if head:
            if not _is_commit_merged_into(repo_path, head, remote_ref):
                if not has_upstream:
                    return "unpushed_commits", f"branch has no upstream and is not merged into {remote_ref}"
                return "unmerged", f"HEAD {head[:12]} is not an ancestor of {remote_ref}"
        else:
            return "unmerged", "worktree has no HEAD commit"

    return None, None


def _execute_git_worktree_remove(
    repo_path: Path,
    wt_path: Path,
    *,
    max_retries: int,
    base_backoff_s: float,
) -> tuple[bool, int, str]:
    retries = max(1, int(max_retries))
    last_err = ""
    for attempt in range(1, retries + 1):
        proc = _run_git(["worktree", "remove", os.fspath(wt_path)], cwd=repo_path)
        if proc.returncode == 0:
            return True, attempt, ""
        last_err = (proc.stderr or proc.stdout or "").strip()
        low_err = last_err.lower()
        if any(tok in low_err for tok in _NON_RETRYABLE_STDERR_TOKENS):
            return False, attempt, last_err
        if attempt < retries and base_backoff_s > 0:
            time.sleep(base_backoff_s * (2 ** (attempt - 1)))
    return False, retries, last_err


def _make_skipped_entry(
    rec: dict[str, Any],
    reason_code: str,
    reason: str,
    *,
    root_kind: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "path": str(rec.get("path", "")),
        "branch": rec.get("branch"),
        "head": str(rec.get("head") or ""),
        "detached": bool(rec.get("detached")),
        "reason_code": reason_code,
        "reason": reason,
    }
    if root_kind is not None:
        entry["root_kind"] = root_kind
    return entry


def remove_worktree_safe(
    path: str | Path,
    *,
    repo: str | Path | None = None,
    repo_root: str | Path | None = None,
    base_ref: str = "origin/main",
    dry_run: bool = True,
    max_retries: int = 4,
    base_backoff_s: float = 0.25,
    prune: bool = False,
    protect_globs: list[str] | tuple[str, ...] | None = None,
    manifests: list[str | Path] | None = None,
    shifts_dirs: list[str | Path] | None = None,
    skip_pid_probe: bool = False,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    """Safely remove a single registered git worktree after passing all safety checks."""
    ks_active = _kill_switch_active()
    effective_dry_run = True if ks_active else bool(dry_run)
    target_path = Path(path)
    repo_path = Path(repo if repo is not None else (repo_root if repo_root is not None else "."))
    cwd_path = Path(cwd) if cwd is not None else Path.cwd()

    result: dict[str, Any] = {
        "ok": False,
        "path": os.fspath(target_path),
        "removed": False,
        "attempts": 0,
        "pruned": False,
        "reason_code": None,
        "error": None,
        "dry_run": effective_dry_run,
        "kill_switch_active": ks_active,
    }

    if not target_path.exists() and not os.path.lexists(target_path):
        result["reason_code"] = "missing_path"
        result["error"] = "worktree path does not exist on disk"
        return result

    if _is_reparse_or_symlink(target_path):
        result["reason_code"] = "symlink_or_reparse"
        result["error"] = "worktree path is a symlink or reparse point"
        return result

    ss_guard = guard_worktree_smartscripts_junction(target_path, unlink=False)
    if not ss_guard["safe"]:
        result["reason_code"] = "smartscripts_junction"
        result["error"] = ss_guard["reason"]
        return result

    list_proc = _run_git(["worktree", "list", "--porcelain"], cwd=repo_path)
    if list_proc.returncode != 0:
        result["reason_code"] = "git_worktree_list_failed"
        result["error"] = list_proc.stderr.strip() or "git worktree list failed"
        return result

    records = _parse_worktree_porcelain(list_proc.stdout)
    target_norm = _norm_path(target_path)
    match_idx: int | None = None
    match_rec: dict[str, Any] | None = None
    for idx, rec in enumerate(records):
        if _norm_path(rec.get("path", "")) == target_norm:
            match_idx = idx
            match_rec = rec
            break

    if match_idx is None or match_rec is None or match_idx == 0:
        result["reason_code"] = (
            "protected_main" if match_idx == 0 else "unregistered_worktree"
        )
        result["error"] = (
            "cannot remove primary repository worktree"
            if match_idx == 0
            else "path is not a registered non-main git worktree"
        )
        return result

    bindings = _load_bindings(repo_path, manifests=manifests, shifts_dirs=shifts_dirs)
    if bindings.get("explicit_manifest_error"):
        result["reason_code"] = "corrupt_binding_metadata"
        result["error"] = bindings["explicit_manifest_error"]
        return result

    remote_ref = _resolve_remote_ref(repo_path, base_ref)
    protect_patterns = tuple(DEFAULT_PROTECT_GLOBS) + tuple(protect_globs or ())
    reason_code, reason = _evaluate_worktree_safety(
        match_rec,
        idx=match_idx,
        all_records=records,
        repo_path=repo_path,
        remote_ref=remote_ref,
        protect_patterns=protect_patterns,
        bindings=bindings,
        dry_run=effective_dry_run,
        skip_pid_probe=skip_pid_probe,
        cwd_path=cwd_path,
    )
    if reason_code is not None:
        result["reason_code"] = reason_code
        result["error"] = reason
        return result

    if effective_dry_run:
        result["ok"] = True
        result["reason_code"] = "dry_run_ok"
        return result

    removed, attempts, err = _execute_git_worktree_remove(
        repo_path,
        Path(match_rec["path"]),
        max_retries=max_retries,
        base_backoff_s=base_backoff_s,
    )
    result["attempts"] = attempts
    if not removed:
        result["reason_code"] = "git_worktree_remove_failed"
        result["error"] = err or "git worktree remove failed"
        return result

    result["removed"] = True
    result["ok"] = True
    if prune:
        prune_proc = _run_git(["worktree", "prune"], cwd=repo_path)
        result["pruned"] = prune_proc.returncode == 0
    return result


def gc_worktrees(
    repo: str | Path | None = None,
    *,
    repo_root: str | Path | None = None,
    worktree_root: str | Path | None = None,
    base_ref: str = "origin/main",
    base_branch: str | None = None,
    merged_only: bool = True,
    dry_run: bool = True,
    apply: bool | None = None,
    prune: bool = False,
    stale_hours: float = DEFAULT_STALE_HOURS,
    max_remove: int | None = None,
    cooldown_minutes: int = DEFAULT_COOLDOWN_MINUTES,
    no_cooldown: bool = False,
    protect_globs: list[str] | tuple[str, ...] | None = None,
    manifests: list[str | Path] | None = None,
    shifts_dirs: list[str | Path] | None = None,
    skip_pid_probe: bool = False,
    fail_on_lock: bool = False,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    """Scan registered worktrees and dry-run or safely remove eligible stale ones."""
    _ = merged_only  # Fail-closed unmerged protection is always enforced.
    ks_active = _kill_switch_active()
    requested_dry_run = (not apply) if apply is not None else bool(dry_run)
    effective_dry_run = True if ks_active else requested_dry_run
    effective_base_ref = base_branch if base_branch is not None else base_ref
    repo_path = Path(repo if repo is not None else (repo_root if repo_root is not None else "."))
    cwd_path = Path(cwd) if cwd is not None else Path.cwd()
    now_epoch = time.time()

    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": False,
        "repo": os.fspath(repo_path),
        "canonical_worktree_root": os.fspath(resolve_canonical_worktree_root(repo_path)),
        "legacy_worktree_roots": list(LEGACY_WORKTREE_ROOTS),
        "base_ref": effective_base_ref,
        "dry_run": effective_dry_run,
        "kill_switch_active": ks_active,
        "exit_code": EXIT_ERROR,
        "scanned_count": 0,
        "candidate_count": 0,
        "removed_count": 0,
        "skipped_count": 0,
        "pruned": False,
        "candidates": [],
        "skipped": [],
        "removed": [],
        "errors": [],
        "lock_status": "not_acquired",
        "cooldown_status": "not_checked",
        "timestamp_utc": _utc_now_iso(),
        "summary": "",
        "counts": {},
    }

    def _finalize(ok: bool, exit_code: int) -> dict[str, Any]:
        receipt["ok"] = ok
        receipt["exit_code"] = exit_code
        receipt["candidate_count"] = len(receipt["candidates"])
        receipt["removed_count"] = len(receipt["removed"])
        receipt["skipped_count"] = len(receipt["skipped"])
        payload = _build_summary_payload(receipt)
        receipt["counts"] = payload
        receipt["summary"] = _format_summary(receipt)
        return receipt

    if stale_hours < 0:
        receipt["errors"].append("stale_hours must be >= 0")
        return _finalize(False, EXIT_BAD_ARGS)
    if max_remove is not None and max_remove < 0:
        receipt["errors"].append("max_remove must be >= 0")
        return _finalize(False, EXIT_BAD_ARGS)
    if cooldown_minutes < 0:
        receipt["errors"].append("cooldown_minutes must be >= 0")
        return _finalize(False, EXIT_BAD_ARGS)

    bindings = _load_bindings(repo_path, manifests=manifests, shifts_dirs=shifts_dirs)
    if bindings.get("explicit_manifest_error"):
        receipt["errors"].append(bindings["explicit_manifest_error"])
        receipt["skipped"].append(
            {
                "path": os.fspath(repo_path),
                "branch": None,
                "head": "",
                "detached": False,
                "reason_code": "corrupt_binding_metadata",
                "reason": bindings["explicit_manifest_error"],
            }
        )
        return _finalize(False, EXIT_BAD_ARGS)

    common_dir = _resolve_git_common_dir(repo_path)
    lock_path = common_dir / _LOCK_FILENAME
    cooldown_path = common_dir / _COOLDOWN_FILENAME
    lock_held = False

    if not effective_dry_run:
        if not no_cooldown and _check_cooldown(cooldown_path, cooldown_minutes, now_epoch):
            receipt["cooldown_status"] = "skipped_cooldown"
            return _finalize(True, EXIT_SKIPPED)
        receipt["cooldown_status"] = "ok"
        acquired, lock_status = _acquire_lock(lock_path)
        receipt["lock_status"] = lock_status
        if not acquired:
            if fail_on_lock:
                receipt["errors"].append(f"failed to acquire lock: {lock_status}")
                return _finalize(False, EXIT_ERROR)
            return _finalize(True, EXIT_SKIPPED)
        lock_held = True
    else:
        receipt["cooldown_status"] = "dry_run"
        receipt["lock_status"] = "dry_run"

    try:
        list_proc = _run_git(["worktree", "list", "--porcelain"], cwd=repo_path)
        if list_proc.returncode != 0:
            receipt["errors"].append(list_proc.stderr.strip() or "git worktree list failed")
            return _finalize(False, EXIT_ERROR)

        records = _parse_worktree_porcelain(list_proc.stdout)
        remote_ref = _resolve_remote_ref(repo_path, effective_base_ref)
        protect_patterns = tuple(DEFAULT_PROTECT_GLOBS) + tuple(protect_globs or ())
        wt_root_path = Path(worktree_root) if worktree_root is not None else None

        for idx, rec in enumerate(records):
            wt_raw = str(rec.get("path", ""))
            wt_path = Path(wt_raw)
            if wt_root_path is not None and not _is_under_root(wt_path, wt_root_path):
                continue
            receipt["scanned_count"] += 1
            root_kind = classify_worktree_root_kind(wt_raw, repo_path)

            reason_code, reason = _evaluate_worktree_safety(
                rec,
                idx=idx,
                all_records=records,
                repo_path=repo_path,
                remote_ref=remote_ref,
                protect_patterns=protect_patterns,
                bindings=bindings,
                dry_run=effective_dry_run,
                skip_pid_probe=skip_pid_probe,
                cwd_path=cwd_path,
            )
            if reason_code is not None:
                receipt["skipped"].append(
                    _make_skipped_entry(rec, reason_code, reason or reason_code, root_kind=root_kind)
                )
                continue

            if stale_hours > 0:
                age_hours = _worktree_age_hours(wt_path, now_epoch)
                if age_hours is None or age_hours < stale_hours:
                    detail = (
                        "unable to determine worktree age"
                        if age_hours is None
                        else f"age {age_hours:.2f}h < stale_hours {stale_hours:.2f}h"
                    )
                    receipt["skipped"].append(
                        _make_skipped_entry(rec, "not_stale", detail, root_kind=root_kind)
                    )
                    continue

            if effective_dry_run:
                receipt["candidates"].append(
                    {
                        "path": wt_raw,
                        "branch": rec.get("branch"),
                        "head": str(rec.get("head") or ""),
                        "detached": bool(rec.get("detached")),
                        "root_kind": root_kind,
                    }
                )
                continue

            if max_remove is not None and len(receipt["removed"]) >= max_remove:
                receipt["skipped"].append(
                    _make_skipped_entry(
                        rec,
                        "max_remove_cap",
                        f"max_remove cap ({max_remove}) reached",
                        root_kind=root_kind,
                    )
                )
                continue

            removed, _attempts, err = _execute_git_worktree_remove(
                repo_path,
                wt_path,
                max_retries=4,
                base_backoff_s=0.25,
            )
            if removed:
                receipt["removed"].append(wt_raw)
            else:
                receipt["errors"].append(f"failed to remove {wt_raw}: {err}")
                receipt["skipped"].append(
                    _make_skipped_entry(
                        rec,
                        "git_worktree_remove_failed",
                        err or "remove failed",
                        root_kind=root_kind,
                    )
                )

        if prune and not effective_dry_run:
            prune_proc = _run_git(["worktree", "prune"], cwd=repo_path)
            receipt["pruned"] = prune_proc.returncode == 0
            if prune_proc.returncode != 0:
                receipt["errors"].append(prune_proc.stderr.strip() or "git worktree prune failed")

        if not effective_dry_run:
            _write_cooldown(cooldown_path, now_epoch)

        ok = len(receipt["errors"]) == 0
        return _finalize(ok, EXIT_OK if ok else EXIT_ERROR)
    finally:
        if lock_held:
            _release_lock(lock_path)


def _dir_size_bytes_no_symlink(root: Path) -> int:
    total = 0
    if not root.exists() or _is_reparse_or_symlink(root):
        return 0
    if root.is_file():
        try:
            return root.stat(follow_symlinks=False).st_size
        except OSError:
            return 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if _is_reparse_or_symlink(entry.path):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def assess_worktree_disk_pressure(
    repo: str | Path | None = None,
    *,
    worktree_root: str | Path | None = None,
    ops_root: str | Path | None = None,
    warn_gb: float | None = None,
    block_gb: float | None = None,
) -> dict[str, Any]:
    """Assess disk pressure, per-worktree Cargo target bloat, and dry-run ops bloat."""
    repo_path = Path(repo).resolve() if repo is not None else Path.cwd().resolve()
    wt_root_path = Path(worktree_root).resolve() if worktree_root is not None else None

    disk_status: dict[str, Any] = {}
    recommended_cargo_target_dir: dict[str, Any] | None = None
    if _disk_guard is not None:
        repo_check = _disk_guard.check_disk_space(repo_path, warn_gb=warn_gb, block_gb=block_gb)
        disk_status["repo"] = repo_check
        recommended_cargo_target_dir = repo_check.get("recommended_cargo_target_dir")
        if recommended_cargo_target_dir is None:
            recommended_cargo_target_dir = _disk_guard.resolve_shared_cargo_target_dir()
        if wt_root_path is not None and _norm_path(wt_root_path) != _norm_path(repo_path):
            disk_status["worktree_root"] = _disk_guard.check_disk_space(
                wt_root_path, warn_gb=warn_gb, block_gb=block_gb
            )

    wt_dirs: list[Path] = []
    seen_wt: set[str] = set()

    def _add_wt(p: Path) -> None:
        if not p.exists() or not p.is_dir() or _is_reparse_or_symlink(p):
            return
        norm = _norm_path(p)
        if norm in seen_wt:
            return
        seen_wt.add(norm)
        wt_dirs.append(p)

    list_proc = _run_git(["worktree", "list", "--porcelain"], cwd=repo_path)
    if list_proc.returncode == 0:
        for rec in _parse_worktree_porcelain(list_proc.stdout):
            raw_p = str(rec.get("path") or "").strip()
            if not raw_p:
                continue
            cand = Path(raw_p)
            if wt_root_path is not None and not _is_under_root(cand, wt_root_path):
                continue
            _add_wt(cand)
    if wt_root_path is not None and wt_root_path.is_dir() and not _is_reparse_or_symlink(wt_root_path):
        try:
            for child in sorted(wt_root_path.iterdir()):
                _add_wt(child)
        except OSError:
            pass

    cargo_targets: list[dict[str, Any]] = []
    seen_targets: set[str] = set()
    total_cargo_target_bytes = 0

    def _inspect_target(wt_dir: Path, target_dir: Path) -> None:
        nonlocal total_cargo_target_bytes
        if not target_dir.exists() or not target_dir.is_dir() or _is_reparse_or_symlink(target_dir):
            return
        norm_t = _norm_path(target_dir)
        if norm_t in seen_targets:
            return
        seen_targets.add(norm_t)
        size_b = _dir_size_bytes_no_symlink(target_dir)
        total_cargo_target_bytes += size_b
        cargo_targets.append(
            {
                "worktree": os.fspath(wt_dir),
                "target_path": os.fspath(target_dir),
                "size_bytes": size_b,
                "size_gb": round(size_b / (1024**3), 4),
            }
        )

    for wt_dir in wt_dirs:
        _inspect_target(wt_dir, wt_dir / "target")
        crates_dir = wt_dir / "crates"
        if crates_dir.is_dir() and not _is_reparse_or_symlink(crates_dir):
            try:
                for crate_child in sorted(crates_dir.iterdir()):
                    if crate_child.is_dir() and not _is_reparse_or_symlink(crate_child):
                        _inspect_target(wt_dir, crate_child / "target")
            except OSError:
                continue

    resolved_ops_root: Path | None = (
        Path(ops_root).resolve()
        if ops_root is not None
        else (repo_path.parent / f"{repo_path.name}-ops")
    )
    ops_bloat_summary: dict[str, Any] | None = None
    if _disk_guard is not None and resolved_ops_root is not None and resolved_ops_root.is_dir():
        ops_bloat_summary = _disk_guard.audit_and_reap_ops(
            resolved_ops_root,
            apply=False,
            worktree_root=wt_root_path,
            repo_root=repo_path,
        )

    ok = all(
        bool(info.get("ok", True))
        for info in disk_status.values()
        if isinstance(info, dict)
    )
    if isinstance(ops_bloat_summary, dict) and not ops_bloat_summary.get("ok", True):
        ok = False

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "repo": os.fspath(repo_path),
        "canonical_worktree_root": os.fspath(resolve_canonical_worktree_root(repo_path)),
        "legacy_worktree_roots": list(LEGACY_WORKTREE_ROOTS),
        "disk_status": disk_status,
        "recommended_cargo_target_dir": recommended_cargo_target_dir,
        "cargo_targets": cargo_targets,
        "total_cargo_target_bytes": total_cargo_target_bytes,
        "total_cargo_target_gb": round(total_cargo_target_bytes / (1024**3), 4),
        "ops_bloat_summary": ops_bloat_summary,
        "timestamp_utc": _utc_now_iso(),
    }


def _normalize_closed_epics(closed_epics: Any) -> set[str]:
    if closed_epics is None:
        return set()
    if isinstance(closed_epics, (str, bytes, int)):
        items = [closed_epics]
    else:
        try:
            items = list(closed_epics)
        except TypeError:
            return set()
    normalized: set[str] = set()
    for item in items:
        text = str(item).strip().lstrip("#")
        if text and text.isascii() and text.isdecimal():
            normalized.add(text)
    return normalized


def _matches_closed_epic(rec: dict[str, Any], closed_epic_ids: set[str]) -> str | None:
    if not closed_epic_ids:
        return None
    haystack = f"{rec.get('branch') or ''} {rec.get('path') or ''}"
    for epic in closed_epic_ids:
        if re.search(rf"(?:^|[^0-9]){re.escape(epic)}(?:[^0-9]|$)", haystack):
            return epic
    return None


def reap_merged_or_closed_worktrees(
    repo: str | Path,
    *,
    base_ref: str = "origin/main",
    closed_epics: Any = None,
    apply: bool = False,
    stale_hours: float = 0.0,
    manifests: list[str | Path] | None = None,
    shifts_dirs: list[str | Path] | None = None,
    worktree_root: str | Path | None = None,
    skip_pid_probe: bool = False,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    """Safely reap clean, merged non-main worktrees (prioritizing closed epics).

    Uses ``remove_worktree_safe`` / ``git worktree remove`` (never ``rm -rf``)
    and refuses to touch dirty, locked, shift-bound, manifest-bound, or
    unmerged worktrees even if they belong to a closed epic.
    """
    ks_active = _kill_switch_active()
    effective_dry_run = True if ks_active else (not bool(apply))
    repo_path = Path(repo)
    cwd_path = Path(cwd) if cwd is not None else Path.cwd()
    closed_epic_ids = _normalize_closed_epics(closed_epics)
    now_epoch = time.time()

    removed: list[str] = []
    candidates: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[str] = []

    if stale_hours < 0:
        errors.append("stale_hours must be >= 0")
        return {
            "ok": False,
            "dry_run": effective_dry_run,
            "removed": removed,
            "candidates": candidates,
            "skipped": skipped,
            "errors": errors,
        }

    bindings = _load_bindings(repo_path, manifests=manifests, shifts_dirs=shifts_dirs)
    if bindings.get("explicit_manifest_error"):
        errors.append(str(bindings["explicit_manifest_error"]))
        return {
            "ok": False,
            "dry_run": effective_dry_run,
            "removed": removed,
            "candidates": candidates,
            "skipped": skipped,
            "errors": errors,
        }

    list_proc = _run_git(["worktree", "list", "--porcelain"], cwd=repo_path)
    if list_proc.returncode != 0:
        errors.append(list_proc.stderr.strip() or "git worktree list failed")
        return {
            "ok": False,
            "dry_run": effective_dry_run,
            "removed": removed,
            "candidates": candidates,
            "skipped": skipped,
            "errors": errors,
        }

    records = _parse_worktree_porcelain(list_proc.stdout)
    remote_ref = _resolve_remote_ref(repo_path, base_ref)
    protect_patterns = tuple(DEFAULT_PROTECT_GLOBS)
    wt_root_path = Path(worktree_root) if worktree_root is not None else None

    eligible: list[tuple[bool, str | None, dict[str, Any], str]] = []
    for idx, rec in enumerate(records):
        wt_raw = str(rec.get("path", ""))
        wt_path = Path(wt_raw)
        if wt_root_path is not None and not _is_under_root(wt_path, wt_root_path):
            continue
        root_kind = classify_worktree_root_kind(wt_raw, repo_path)
        if idx == 0:
            skipped.append(
                _make_skipped_entry(
                    rec, "protected_main", "cannot remove primary repository worktree", root_kind=root_kind
                )
            )
            continue

        reason_code, reason = _evaluate_worktree_safety(
            rec,
            idx=idx,
            all_records=records,
            repo_path=repo_path,
            remote_ref=remote_ref,
            protect_patterns=protect_patterns,
            bindings=bindings,
            dry_run=effective_dry_run,
            skip_pid_probe=skip_pid_probe,
            cwd_path=cwd_path,
        )
        if reason_code is not None:
            skipped.append(
                _make_skipped_entry(rec, reason_code, reason or reason_code, root_kind=root_kind)
            )
            continue

        if stale_hours > 0:
            age_hours = _worktree_age_hours(wt_path, now_epoch)
            if age_hours is None or age_hours < stale_hours:
                detail = (
                    "unable to determine worktree age"
                    if age_hours is None
                    else f"age {age_hours:.2f}h < stale_hours {stale_hours:.2f}h"
                )
                skipped.append(_make_skipped_entry(rec, "not_stale", detail, root_kind=root_kind))
                continue

        matched_epic = _matches_closed_epic(rec, closed_epic_ids)
        eligible.append((matched_epic is not None, matched_epic, rec, root_kind))

    # Prioritize clean, merged worktrees belonging to closed epics.
    eligible.sort(key=lambda item: (0 if item[0] else 1, str(item[2].get("path", ""))))

    for is_closed_epic, matched_epic, rec, root_kind in eligible:
        wt_raw = str(rec.get("path", ""))
        cand: dict[str, Any] = {
            "path": wt_raw,
            "branch": rec.get("branch"),
            "head": str(rec.get("head") or ""),
            "detached": bool(rec.get("detached")),
            "root_kind": root_kind,
            "closed_epic": matched_epic if is_closed_epic else None,
        }
        if effective_dry_run:
            candidates.append(cand)
            continue

        rm_res = remove_worktree_safe(
            wt_raw,
            repo=repo_path,
            base_ref=base_ref,
            dry_run=False,
            prune=False,
            manifests=manifests,
            shifts_dirs=shifts_dirs,
            skip_pid_probe=skip_pid_probe,
            cwd=cwd_path,
        )
        if rm_res.get("removed"):
            removed.append(wt_raw)
        else:
            err_msg = str(rm_res.get("error") or rm_res.get("reason_code") or "remove failed")
            errors.append(f"failed to remove {wt_raw}: {err_msg}")
            skipped.append(
                _make_skipped_entry(
                    rec,
                    str(rm_res.get("reason_code") or "git_worktree_remove_failed"),
                    err_msg,
                    root_kind=root_kind,
                )
            )

    return {
        "ok": len(errors) == 0,
        "dry_run": effective_dry_run,
        "removed": removed,
        "candidates": candidates,
        "skipped": skipped,
        "errors": errors,
    }


worktree_gc = gc_worktrees


__all__ = [
    "CANONICAL_WORKTREE_ROOT",
    "LEGACY_WORKTREE_ROOTS",
    "SCHEMA_VERSION",
    "assess_worktree_disk_pressure",
    "classify_worktree_root_kind",
    "format_summary",
    "gc_worktrees",
    "guard_worktree_smartscripts_junction",
    "is_managed_worktree_path",
    "is_smartscripts_junction",
    "main",
    "reap_merged_or_closed_worktrees",
    "remove_worktree_safe",
    "resolve_canonical_worktree_root",
    "resolve_worktree_path",
    "worktree_gc",
]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="worktree_ops",
        description="Safe, fail-closed git worktree garbage collector.",
    )
    parser.add_argument("--repo", "--repo-root", dest="repo", default=".")
    parser.add_argument("--worktree-root", dest="worktree_root", default=None)
    parser.add_argument(
        "--base-ref", "--base-branch", dest="base_ref", default="origin/main"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    mode.add_argument("--apply", dest="apply", action="store_true", default=False)
    parser.add_argument("--prune", action="store_true", default=False)
    parser.add_argument("--stale-hours", type=float, default=DEFAULT_STALE_HOURS)
    parser.add_argument("--max-remove", type=int, default=None)
    parser.add_argument("--cooldown-minutes", type=int, default=DEFAULT_COOLDOWN_MINUTES)
    parser.add_argument("--no-cooldown", action="store_true", default=False)
    parser.add_argument("--protect", action="append", default=None)
    parser.add_argument("--manifest", action="append", default=None)
    parser.add_argument("--shifts-dir", action="append", default=None)
    parser.add_argument("--stale-only", action="store_true", default=False)
    parser.add_argument("--summary", action="store_true", default=False)
    parser.add_argument("--json", action="store_true", default=False)
    parser.add_argument("--skip-pid-probe", action="store_true", default=False)
    parser.add_argument("--fail-on-lock", action="store_true", default=False)
    parser.add_argument("--disk-pressure", action="store_true", default=False)
    parser.add_argument("--ops-root", default=None)
    parser.add_argument("--disk-warn-gb", type=float, default=None)
    parser.add_argument("--disk-block-gb", type=float, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.disk_pressure:
        pressure = assess_worktree_disk_pressure(
            repo=args.repo,
            worktree_root=args.worktree_root,
            ops_root=args.ops_root,
            warn_gb=args.disk_warn_gb,
            block_gb=args.disk_block_gb,
        )
        if args.json:
            print(json.dumps(pressure, indent=2, sort_keys=True))
        else:
            rec = pressure.get("recommended_cargo_target_dir")
            rec_path = rec.get("path", "") if isinstance(rec, dict) else (rec or "")
            repo_ds = (pressure.get("disk_status") or {}).get("repo") or {}
            free_gb = repo_ds.get("free_gb")
            status = repo_ds.get("status", "unknown")
            print(
                f"[DISK-PRESSURE] ok={pressure.get('ok')} status={status} "
                f"free_gb={free_gb} cargo_targets={len(pressure.get('cargo_targets') or [])} "
                f"cargo_target_gb={pressure.get('total_cargo_target_gb')} "
                f"recommended_cargo_target_dir={rec_path}"
            )
        return EXIT_OK if pressure.get("ok") else EXIT_ERROR

    if args.stale_hours < 0:
        print("error: --stale-hours must be >= 0", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.max_remove is not None and args.max_remove < 0:
        print("error: --max-remove must be >= 0", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.cooldown_minutes < 0:
        print("error: --cooldown-minutes must be >= 0", file=sys.stderr)
        return EXIT_BAD_ARGS

    result = gc_worktrees(
        repo=args.repo,
        worktree_root=args.worktree_root,
        base_ref=args.base_ref,
        dry_run=not args.apply,
        apply=args.apply,
        prune=args.prune,
        stale_hours=args.stale_hours,
        max_remove=args.max_remove,
        cooldown_minutes=args.cooldown_minutes,
        no_cooldown=args.no_cooldown,
        protect_globs=args.protect,
        manifests=args.manifest,
        shifts_dirs=args.shifts_dir,
        skip_pid_probe=args.skip_pid_probe,
        fail_on_lock=args.fail_on_lock,
    )

    output_result = _filter_stale_only(result) if args.stale_only else result

    if args.json and args.summary:
        payload = _build_summary_payload(output_result)
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    elif args.json:
        print(json.dumps(output_result, indent=2, sort_keys=True))
    elif args.summary:
        print(_format_summary(output_result))
    elif args.stale_only:
        print(_format_stale_only(result))
    else:
        if "candidates" in result and result.get("dry_run"):
            print(
                f"[DRY-RUN] ok={result.get('ok')} removed=0 "
                f"candidates={len(result.get('candidates', []))} "
                f"skipped={len(result.get('skipped', []))} "
                f"pruned={result.get('pruned')} "
                f"errors={len(result.get('errors', []))}"
            )
        else:
            mode = "DRY-RUN" if result.get("dry_run") else "GC"
            print(
                f"[{mode}] ok={result.get('ok')} "
                f"removed={len(result.get('removed', []))} "
                f"skipped={len(result.get('skipped', []))} "
                f"pruned={result.get('pruned')} "
                f"errors={len(result.get('errors', []))}"
            )

    return int(result.get("exit_code", EXIT_OK if result.get("ok") else EXIT_ERROR))


if __name__ == "__main__":
    raise SystemExit(main())
