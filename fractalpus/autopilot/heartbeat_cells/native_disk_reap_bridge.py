"""Native Pure-Blood S0 disk-hygiene scratch classification bridge.

Discovers the compiled ``disk_reap_s0`` native binary when available and
falls back honestly to a deterministic pure-Python parity implementation when
absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import fnmatch
import json
import os
import stat
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_DISK_REAP_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_DISK_REAP_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0

DEFAULT_SCRATCH_PATTERNS: tuple[str, ...] = (
    "pytest-*",
    "pytest-of-*",
    "blood-db-*",
    "blood_db_*",
    "board-tests-*",
)
DEFAULT_STALE_AGE_SEC: float = 6.0 * 3600.0

_WIN_FILE_ATTRIBUTE_REPARSE_POINT: int = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def _is_reparse_or_symlink(path: Path, st: os.stat_result | None = None) -> bool:
    """Return True if ``path`` is a symlink or Windows NTFS reparse point/junction."""
    try:
        info = st if st is not None else os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    file_attrs = int(getattr(info, "st_file_attributes", 0) or 0)
    return bool(file_attrs & _WIN_FILE_ATTRIBUTE_REPARSE_POINT)


def _norm_key(path: str | Path) -> str:
    """Normalize a path to a canonical case-folded realpath key for overlap checks."""
    raw = str(path)
    try:
        resolved = os.path.realpath(raw)
    except OSError:
        resolved = os.path.abspath(raw)
    return os.path.normcase(os.path.normpath(resolved))


def _paths_overlap(a: str | Path, b: str | Path) -> bool:
    """Return True if two paths are equal or one is an ancestor of the other."""
    ka = _norm_key(a)
    kb = _norm_key(b)
    if ka == kb:
        return True
    try:
        common = os.path.commonpath([ka, kb])
    except ValueError:
        return False
    return common in (ka, kb)


def _matches_scratch_pattern(name: str, patterns: Sequence[str]) -> bool:
    """Return True if ``name`` matches any allowed Fractalpus scratch glob pattern."""
    lowered = name.lower()
    return any(fnmatch.fnmatchcase(lowered, pat.lower()) for pat in patterns)


def _contains_git_marker(path: Path) -> bool:
    """Return True if ``path`` directly contains a ``.git`` file or directory."""
    try:
        os.lstat(path / ".git")
    except OSError:
        return False
    return True


def _measure_tree_bytes(path: Path) -> tuple[int, int]:
    """Recursively measure regular file bytes without following symlinks/junctions."""
    total_bytes = 0
    symlink_skips = 0
    stack: list[Path] = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    entry_path = Path(entry.path)
                    try:
                        st = os.lstat(entry_path)
                    except OSError:
                        continue
                    if _is_reparse_or_symlink(entry_path, st):
                        symlink_skips += 1
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry_path)
                    elif stat.S_ISREG(st.st_mode):
                        total_bytes += int(st.st_size)
        except OSError:
            continue
    return total_bytes, symlink_skips


def resolve_disk_reap_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``disk_reap_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("disk_reap_s0.exe", "disk_reap_s0")
        if sys.platform == "win32"
        else ("disk_reap_s0", "disk_reap_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "disk_reap_s0" / "target" / "release",
        Path("fractalpus-native") / "disk_reap_s0" / "build",
        Path("fractalpus-native") / "disk_reap_s0" / "target",
        Path("fractalpus-native") / "disk_reap_s0",
    )

    search_roots: list[Path] = []
    if repo_root is not None:
        search_roots.append(Path(repo_root).resolve())
    else:
        here = Path(__file__).resolve()
        if len(here.parents) >= 4:
            search_roots.append(here.parents[3])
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


def _normalize_entry(entry: dict[str, Any]) -> dict[str, Any]:
    raw_path = str(entry.get("path", ""))
    raw_name = str(entry.get("name") or (Path(raw_path).name if raw_path else ""))
    return {
        "path": raw_path,
        "name": raw_name,
        "is_dir": bool(entry.get("is_dir", False)),
        "is_reparse_or_symlink": bool(entry.get("is_reparse_or_symlink", False)),
        "age_sec": max(0.0, float(entry.get("age_sec", 0.0))),
        "has_git_marker": bool(entry.get("has_git_marker", False)),
        "size_bytes": max(0, int(entry.get("size_bytes", 0))),
    }


def _classify_python_reference(
    entries: Sequence[dict[str, Any]],
    *,
    patterns: Sequence[str],
    protected_paths: Sequence[str],
    max_age_sec: float,
    fallback_reason: str | None,
    t0_ns: int,
) -> dict[str, Any]:
    """Deterministic pure-Python parity implementation of Blood S0 disk-reap classification."""
    decisions: list[dict[str, Any]] = []
    reclaimable_bytes = 0
    counts: dict[str, int] = {
        "stale_scratch": 0,
        "fresh": 0,
        "protected_worktree": 0,
        "symlink_or_junction": 0,
        "not_dir": 0,
        "non_fractalpus": 0,
    }

    for item in entries:
        path_str = item["path"]
        name = item["name"]
        size_bytes = int(item["size_bytes"])

        if not _matches_scratch_pattern(name, patterns):
            classification = "non_fractalpus"
        elif item["is_reparse_or_symlink"]:
            classification = "symlink_or_junction"
        elif not item["is_dir"]:
            classification = "not_dir"
        elif float(item["age_sec"]) <= max_age_sec:
            classification = "fresh"
        elif item["has_git_marker"] or any(_paths_overlap(path_str, prot) for prot in protected_paths):
            classification = "protected_worktree"
        else:
            classification = "stale_scratch"
            reclaimable_bytes += size_bytes

        counts[classification] += 1
        decisions.append(
            {
                "path": path_str,
                "name": name,
                "classification": classification,
                "reap": classification == "stale_scratch",
                "size_bytes": size_bytes,
            }
        )

    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    return {
        "ok": True,
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": fallback_reason,
        "elapsed_ms": elapsed_ms,
        "max_age_sec": float(max_age_sec),
        "reclaimable_bytes": reclaimable_bytes,
        "counts": counts,
        "decisions": decisions,
    }


def _invoke_native_classify(
    binary: Path,
    entries: Sequence[dict[str, Any]],
    *,
    patterns: Sequence[str],
    protected_paths: Sequence[str],
    max_age_sec: float,
    t0_ns: int,
) -> tuple[dict[str, Any] | None, str | None]:
    request_payload = json.dumps(
        {
            "op": "classify",
            "max_age_sec": float(max_age_sec),
            "patterns": list(patterns),
            "protected_paths": list(protected_paths),
            "entries": list(entries),
        },
        ensure_ascii=False,
    )
    try:
        proc = subprocess.run(
            [str(binary)],
            input=request_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_DEFAULT_SUBPROCESS_TIMEOUT_S,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"native_exec_error:{type(exc).__name__}:{exc}"

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        err_snip = (proc.stderr or "").strip()[:200]
        return None, f"native_empty_stdout(rc={proc.returncode}):{err_snip}"

    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        if proc.returncode != 0:
            err_snip = (proc.stderr or raw_out).strip()[:200]
            return None, f"native_nonzero_exit({proc.returncode}):{err_snip}"
        return None, f"native_invalid_json:{exc}"

    if not isinstance(parsed, dict):
        return None, "native_non_object_json"

    if proc.returncode != 0:
        err_snip = (proc.stderr or "").strip()[:200]
        return None, f"native_nonzero_exit({proc.returncode}):{err_snip}"

    if parsed.get("ok") is not True:
        err_code = str(parsed.get("error_code") or "NATIVE_ERROR")
        return None, f"native_failed:{err_code}"

    raw_decisions = parsed.get("decisions")
    if not isinstance(raw_decisions, list):
        return None, "native_missing_required_fields"
    if "reclaimable_bytes" not in parsed:
        return None, "native_missing_required_fields"

    decisions: list[dict[str, Any]] = []
    counts: dict[str, int] = {
        "stale_scratch": 0,
        "fresh": 0,
        "protected_worktree": 0,
        "symlink_or_junction": 0,
        "not_dir": 0,
        "non_fractalpus": 0,
    }
    for item in raw_decisions:
        if not isinstance(item, dict) or "classification" not in item or "path" not in item:
            return None, "native_invalid_decision_entry"
        cls = str(item["classification"])
        counts[cls] = counts.get(cls, 0) + 1
        decisions.append(
            {
                "path": str(item["path"]),
                "name": str(item.get("name") or Path(str(item["path"])).name),
                "classification": cls,
                "reap": bool(item.get("reap", cls == "stale_scratch")),
                "size_bytes": max(0, int(item.get("size_bytes", 0))),
            }
        )

    elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    return {
        "ok": True,
        "backend": "native_blood_s0",
        "used_native": True,
        "fallback_reason": None,
        "elapsed_ms": elapsed_ms,
        "max_age_sec": float(max_age_sec),
        "reclaimable_bytes": max(0, int(parsed["reclaimable_bytes"])),
        "counts": counts,
        "decisions": decisions,
    }, None


def classify_scratch_entries(
    entries: Sequence[dict[str, Any]],
    *,
    patterns: Sequence[str] = DEFAULT_SCRATCH_PATTERNS,
    protected_paths: Sequence[str | Path] = (),
    max_age_sec: float = DEFAULT_STALE_AGE_SEC,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Classify candidate scratch entries via Blood S0 or pure-Python parity fallback."""
    t0_ns = time.perf_counter_ns()
    normalized_entries = [_normalize_entry(entry) for entry in entries]
    prot_strs = [str(p) for p in protected_paths if p is not None and str(p).strip()]
    fallback_reason: str | None = None

    if force_python:
        fallback_reason = "force_python"
    elif _env_disabled():
        fallback_reason = "disabled_by_env"
    else:
        binary = resolve_disk_reap_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is None:
            fallback_reason = "native_binary_not_found"
        else:
            native_res, err = _invoke_native_classify(
                binary,
                normalized_entries,
                patterns=patterns,
                protected_paths=prot_strs,
                max_age_sec=max_age_sec,
                t0_ns=t0_ns,
            )
            if native_res is not None:
                return native_res
            fallback_reason = err or "native_invocation_failed"

    return _classify_python_reference(
        normalized_entries,
        patterns=patterns,
        protected_paths=prot_strs,
        max_age_sec=max_age_sec,
        fallback_reason=fallback_reason,
        t0_ns=t0_ns,
    )


def plan_scratch_reap(
    scan_roots: Sequence[str | Path],
    *,
    patterns: Sequence[str] = DEFAULT_SCRATCH_PATTERNS,
    protected_paths: Sequence[str | Path] = (),
    max_age_sec: float = DEFAULT_STALE_AGE_SEC,
    now_ts: float | None = None,
    measure_bytes: bool = True,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Scan ``scan_roots`` safely with ``lstat`` and return a S0 reap classification plan."""
    now = float(now_ts) if now_ts is not None else time.time()
    entries: list[dict[str, Any]] = []
    scan_errors: list[str] = []
    roots_scanned: list[str] = []
    tree_symlink_skips: dict[str, int] = {}

    for root_raw in scan_roots:
        root = Path(root_raw)
        roots_scanned.append(str(root))
        try:
            with os.scandir(root) as it:
                dir_entries = list(it)
        except OSError as exc:
            scan_errors.append(f"root_scandir:{root}:{exc}")
            continue

        for entry in dir_entries:
            entry_path = Path(entry.path)
            try:
                st = os.lstat(entry_path)
            except OSError as exc:
                scan_errors.append(f"lstat:{entry_path}:{exc}")
                continue

            is_link = _is_reparse_or_symlink(entry_path, st)
            is_dir = (not is_link) and stat.S_ISDIR(st.st_mode)
            age_sec = max(0.0, now - float(st.st_mtime))
            has_git = is_dir and _contains_git_marker(entry_path)
            size_bytes = 0
            if (
                measure_bytes
                and is_dir
                and not has_git
                and age_sec > max_age_sec
                and _matches_scratch_pattern(entry.name, patterns)
            ):
                size_bytes, link_skips = _measure_tree_bytes(entry_path)
                if link_skips:
                    tree_symlink_skips[str(entry_path)] = link_skips

            entries.append(
                {
                    "path": str(entry_path),
                    "name": entry.name,
                    "is_dir": is_dir,
                    "is_reparse_or_symlink": is_link,
                    "age_sec": age_sec,
                    "has_git_marker": has_git,
                    "size_bytes": size_bytes,
                }
            )

    result = classify_scratch_entries(
        entries,
        patterns=patterns,
        protected_paths=protected_paths,
        max_age_sec=max_age_sec,
        binary_path=binary_path,
        repo_root=repo_root,
        force_python=force_python,
    )
    result["roots_scanned"] = roots_scanned
    result["scan_errors"] = scan_errors
    result["tree_symlink_skips"] = tree_symlink_skips
    return result


__all__ = [
    "DEFAULT_SCRATCH_PATTERNS",
    "DEFAULT_STALE_AGE_SEC",
    "classify_scratch_entries",
    "plan_scratch_reap",
    "resolve_disk_reap_s0_binary",
]
