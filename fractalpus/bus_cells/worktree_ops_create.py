"""Worktree path resolution, git inspection, binding discovery, and S0 classifiers.

Extracted from ``fractalpus/worktree_ops.py`` via Strangler-Fig decomposition.
This module has zero imports back to ``fractalpus.worktree_ops``.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:  # pragma: no cover - direct-script / python -I -S fallback
    import importlib.util as _importlib_util

    _subproc_utils_path = Path(__file__).resolve().parents[1] / "subprocess_utils.py"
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
except (ImportError, OSError, RuntimeError):
    try:
        from .. import disk_guard as _disk_guard  # type: ignore[no-redef]
    except (ImportError, OSError, RuntimeError):
        try:
            import disk_guard as _disk_guard  # type: ignore[import-not-found,no-redef]
        except (ImportError, OSError, RuntimeError):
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

# Resolved dir -> {filepath: (mtime_ns, size, parsed_record)}
_SHIFT_CARD_CACHE: dict[str, dict[str, tuple[int, int, dict[str, Any]]]] = {}


def find_worktree_diff_s0_binary(repo_root: Path | str | None = None) -> Path | None:
    """Locate the native ``worktree_diff_s0`` Blood S0 binary if built."""
    root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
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
            except (AttributeError, OSError):
                err = 0
            return err == _ERROR_ACCESS_DENIED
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
    """Guard against Windows NTFS junctions / symlinks on ``.ops/smartscripts``."""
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
    return status not in TERMINAL_SHIFT_STATUSES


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
