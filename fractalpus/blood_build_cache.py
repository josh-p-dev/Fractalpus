"""Incremental SHA-256 content-addressed build cache for Blood workspace targets.

Pure Python 3.10+ stdlib only. Safe under ``python -B``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
CACHE_ENV_VAR = "FRACTALPUS_BLOOD_CACHE_DIR"
BLOOD_BUILD_TIMEOUT_ENV_VAR = "FRACTALPUS_BLOOD_BUILD_TIMEOUT_SECONDS"
DEFAULT_BLOOD_BUILD_TIMEOUT_SECONDS = 300.0
BLOOD_LOCK_STALE_ENV_VAR = "FRACTALPUS_BLOOD_LOCK_STALE_SECONDS"
DEFAULT_BLOOD_LOCK_STALE_SECONDS = 600.0
_BUILD_LOCK_FILENAME = ".build.lock"
DEFAULT_CACHE_RELPATH = Path(".ops") / "blood_cache"
DEFAULT_NATIVE_RELPATH = Path("fractalpus-native")
_EXCLUDED_DIRS = frozenset(
    {
        "target",
        ".blood-cache",
        ".git",
        "__pycache__",
        "neg_compile_test",
        "negative_compile",
    }
)
_GLOBAL_WORKSPACE_FILES = (
    "workspace.blood",
    "package.lock",
    "toolchain/toolchain.lock.json",
    "toolchain/BLOOD_VERSION",
)
_MANIFEST_NAMES = frozenset({"package.blood", "package.lock"})
_SOURCE_SUFFIXES = frozenset({".blood"})
_FFI_SUFFIXES = frozenset({".c", ".h"})

_QUOTED_STR_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_MEMBERS_BLOCK_RE = re.compile(r"\bmembers\s*:\s*\[([^\]]*)\]", re.DOTALL)
_FIELD_STR_RE = {
    field: re.compile(rf'\b{field}\s*:\s*"((?:[^"\\]|\\.)*)"')
    for field in ("name", "version", "entry", "src")
}
_LOCAL_DEP_PATH_RE = re.compile(r'\bpath\s*:\s*"((?:[^"\\]|\\.)*)"')
_C_SOURCES_BLOCK_RE = re.compile(r"\bc_sources\s*:\s*\[([^\]]*)\]", re.DOTALL)
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class TargetInfo:
    name: str
    rel_dir: str
    abs_dir: Path
    manifest_path: Path | None
    local_deps: tuple[str, ...]
    source_files: tuple[Path, ...]
    ffi_files: tuple[Path, ...]


@dataclass(frozen=True)
class TargetBuildResult:
    target: str
    input_hash: str
    cache_hit: bool
    rebuilt: bool
    status: str
    elapsed_ms: float
    artifact_path: str | None
    manifest_path: str | None
    reason: str
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "input_hash": self.input_hash,
            "cache_hit": self.cache_hit,
            "rebuilt": self.rebuilt,
            "status": self.status,
            "elapsed_ms": self.elapsed_ms,
            "artifact_path": self.artifact_path,
            "manifest_path": self.manifest_path,
            "reason": self.reason,
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
        }


@dataclass(frozen=True)
class BuildCacheReceipt:
    schema_version: str
    workspace_root: str
    cache_dir: str
    profile: str
    cache_hit: bool
    elapsed_ms: float
    input_hash: str
    targets_skipped: list[str]
    targets_rebuilt: list[str]
    targets: list[TargetBuildResult]
    errors: list[str]

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "workspace_root": self.workspace_root,
            "cache_dir": self.cache_dir,
            "profile": self.profile,
            "cache_hit": self.cache_hit,
            "elapsed_ms": self.elapsed_ms,
            "input_hash": self.input_hash,
            "targets_skipped": list(self.targets_skipped),
            "targets_rebuilt": list(self.targets_rebuilt),
            "targets": [t.to_dict() for t in self.targets],
            "errors": list(self.errors),
            "ok": self.ok,
        }


def _strip_line_comments(text: str) -> str:
    """Strip ``//`` line comments while preserving string literals."""
    out_lines: list[str] = []
    for line in text.splitlines():
        in_str = False
        escaped = False
        cut = len(line)
        for idx, ch in enumerate(line):
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_str:
                escaped = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if not in_str and ch == "/" and idx + 1 < len(line) and line[idx + 1] == "/":
                cut = idx
                break
        out_lines.append(line[:cut])
    return "\n".join(out_lines)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_cache_name(name: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", name.strip()).strip("._-")
    return cleaned or "target"


def _normalize_rel_dir(rel_dir: str) -> str:
    norm = rel_dir.replace("\\", "/").strip("/")
    return norm if norm else "."


def resolve_repo_root(workspace_root: Path | str | None = None) -> tuple[Path, Path]:
    """Return ``(repo_root, workspace_root)``."""
    if workspace_root is None:
        ws = Path(__file__).resolve().parent.parent / DEFAULT_NATIVE_RELPATH
        return ws.parent, ws

    candidate = Path(workspace_root).resolve()
    if (candidate / "workspace.blood").is_file():
        return candidate.parent, candidate
    nested = candidate / DEFAULT_NATIVE_RELPATH
    if (nested / "workspace.blood").is_file():
        return candidate, nested
    return candidate.parent, candidate


def resolve_cache_dir(
    repo_root: Path,
    cache_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the build cache directory (explicit arg > env var > default)."""
    if cache_dir is not None:
        return Path(cache_dir)
    effective_env: Mapping[str, str] = os.environ if env is None else env
    env_val = effective_env.get(CACHE_ENV_VAR, "").strip()
    if env_val:
        return Path(env_val)
    return repo_root / DEFAULT_CACHE_RELPATH


def parse_workspace_members(workspace_blood_path: Path) -> list[str]:
    """Strip ``//`` comments and extract quoted entries from ``members: [ ... ]``."""
    text = _strip_line_comments(workspace_blood_path.read_text(encoding="utf-8"))
    match = _MEMBERS_BLOCK_RE.search(text)
    if not match:
        return []
    return _QUOTED_STR_RE.findall(match.group(1))


def parse_package_manifest(package_blood_path: Path) -> dict[str, Any]:
    """Parse key fields from a ``package.blood`` manifest."""
    text = _strip_line_comments(package_blood_path.read_text(encoding="utf-8"))
    result: dict[str, Any] = {
        "name": None,
        "version": None,
        "entry": None,
        "src": None,
        "local_deps": [],
        "c_sources": [],
    }
    for field, pattern in _FIELD_STR_RE.items():
        match = pattern.search(text)
        if match:
            result[field] = match.group(1)

    deps_seen: list[str] = []
    for dep_path in _LOCAL_DEP_PATH_RE.findall(text):
        if dep_path not in deps_seen:
            deps_seen.append(dep_path)
    result["local_deps"] = deps_seen

    c_sources: list[str] = []
    for block in _C_SOURCES_BLOCK_RE.findall(text):
        for src in _QUOTED_STR_RE.findall(block):
            if src not in c_sources:
                c_sources.append(src)
    result["c_sources"] = c_sources
    return result


def _is_relative_to(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _collect_root_files(
    workspace_root: Path,
    src_subdir: str | None,
    c_sources: Sequence[str],
    member_abs_dirs: set[Path],
) -> tuple[list[Path], list[Path]]:
    sources: set[Path] = set()
    ffi: set[Path] = set()

    for entry in sorted(workspace_root.iterdir()):
        if not entry.is_file():
            continue
        if entry.suffix in _SOURCE_SUFFIXES or entry.name in _MANIFEST_NAMES or entry.name == "workspace.blood":
            if entry.name not in _MANIFEST_NAMES and entry.name != "workspace.blood":
                sources.add(entry.resolve())
        elif entry.suffix in _FFI_SUFFIXES:
            ffi.add(entry.resolve())

    if src_subdir:
        src_path = (workspace_root / src_subdir).resolve()
        if src_path.is_dir():
            for root_s, dirs, files in os.walk(src_path):
                cur = Path(root_s).resolve()
                dirs[:] = sorted(
                    d
                    for d in dirs
                    if d not in _EXCLUDED_DIRS and (cur / d).resolve() not in member_abs_dirs
                )
                for fname in sorted(files):
                    fpath = (cur / fname).resolve()
                    if fpath.suffix in _SOURCE_SUFFIXES:
                        sources.add(fpath)
                    elif fpath.suffix in _FFI_SUFFIXES:
                        ffi.add(fpath)

    for rel in c_sources:
        cpath = (workspace_root / rel).resolve()
        if cpath.is_file():
            ffi.add(cpath)

    return sorted(sources), sorted(ffi)


def _collect_member_files(
    member_dir: Path,
    c_sources: Sequence[str],
    other_member_dirs: set[Path],
) -> tuple[list[Path], list[Path]]:
    sources: set[Path] = set()
    ffi: set[Path] = set()

    for root_s, dirs, files in os.walk(member_dir):
        cur = Path(root_s).resolve()
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in _EXCLUDED_DIRS and (cur / d).resolve() not in other_member_dirs
        )
        for fname in sorted(files):
            fpath = (cur / fname).resolve()
            if fpath.name in _MANIFEST_NAMES:
                continue
            if fpath.suffix in _SOURCE_SUFFIXES:
                sources.add(fpath)
            elif fpath.suffix in _FFI_SUFFIXES:
                ffi.add(fpath)

    for rel in c_sources:
        cpath = (member_dir / rel).resolve()
        if cpath.is_file():
            ffi.add(cpath)

    return sorted(sources), sorted(ffi)


def discover_targets(workspace_root: Path) -> dict[str, TargetInfo]:
    """Discover Blood workspace members and their isolated source/FFI/dep metadata."""
    ws_root = workspace_root.resolve()
    ws_file = ws_root / "workspace.blood"
    if ws_file.is_file():
        raw_members = parse_workspace_members(ws_file)
    else:
        raw_members = [
            entry.name
            for entry in sorted(ws_root.iterdir())
            if entry.is_dir()
            and entry.name not in _EXCLUDED_DIRS
            and (entry / "package.blood").is_file()
        ]

    member_entries: list[tuple[str, Path, Path | None, dict[str, Any]]] = []
    seen_dirs: set[Path] = set()
    for raw in raw_members:
        rel_dir = _normalize_rel_dir(raw)
        abs_dir = ws_root if rel_dir == "." else (ws_root / rel_dir).resolve()
        if not abs_dir.is_dir() or abs_dir in seen_dirs:
            continue
        seen_dirs.add(abs_dir)
        manifest_path = abs_dir / "package.blood"
        if manifest_path.is_file():
            parsed = parse_package_manifest(manifest_path)
            manifest: Path | None = manifest_path.resolve()
        else:
            parsed = {"name": None, "version": None, "entry": None, "src": None, "local_deps": [], "c_sources": []}
            manifest = None
        member_entries.append((rel_dir, abs_dir, manifest, parsed))

    dir_to_name: dict[Path, str] = {}
    member_abs_dirs: set[Path] = {abs_dir for _, abs_dir, _, _ in member_entries}

    for rel_dir, abs_dir, _, parsed in member_entries:
        pkg_name = parsed.get("name")
        if pkg_name:
            name = str(pkg_name)
        elif rel_dir == ".":
            name = "root"
        else:
            name = abs_dir.name
        if name in dir_to_name.values():
            name = rel_dir.replace("/", "_")
        dir_to_name[abs_dir] = name

    targets: dict[str, TargetInfo] = {}
    for rel_dir, abs_dir, manifest, parsed in member_entries:
        name = dir_to_name[abs_dir]
        other_member_dirs = {d for d in member_abs_dirs if d != abs_dir}
        c_sources = parsed.get("c_sources") or []
        if rel_dir == ".":
            src_files, ffi_files = _collect_root_files(
                ws_root,
                parsed.get("src"),
                c_sources,
                other_member_dirs,
            )
        else:
            src_files, ffi_files = _collect_member_files(
                abs_dir,
                c_sources,
                other_member_dirs,
            )

        resolved_deps: list[str] = []
        for raw_dep in parsed.get("local_deps") or []:
            dep_dir = (abs_dir / raw_dep).resolve()
            dep_name = dir_to_name.get(dep_dir)
            if dep_name and dep_name not in resolved_deps:
                resolved_deps.append(dep_name)

        targets[name] = TargetInfo(
            name=name,
            rel_dir=rel_dir,
            abs_dir=abs_dir,
            manifest_path=manifest,
            local_deps=tuple(resolved_deps),
            source_files=tuple(src_files),
            ffi_files=tuple(ffi_files),
        )

    return targets


def _rel_key(workspace_root: Path, path: Path) -> str:
    resolved = path.resolve()
    ws_root = workspace_root.resolve()
    if _is_relative_to(resolved, ws_root):
        return resolved.relative_to(ws_root).as_posix()
    return resolved.as_posix()


def compute_target_input_hash(
    workspace_root: Path,
    target: TargetInfo,
    all_targets: Mapping[str, TargetInfo],
    *,
    profile: str = "debug",
    flags: Sequence[str] = (),
) -> tuple[str, dict[str, str]]:
    """Compute a deterministic SHA-256 input hash for ``target`` and its transitive deps."""
    ws_root = workspace_root.resolve()
    file_hashes: dict[str, str] = {}

    def record_file(path: Path | None) -> None:
        if path is None or not path.is_file():
            return
        key = _rel_key(ws_root, path)
        if key not in file_hashes:
            file_hashes[key] = _sha256_file(path)

    for rel in _GLOBAL_WORKSPACE_FILES:
        record_file(ws_root / rel)

    visited: set[str] = set()
    stack: list[TargetInfo] = [target]
    while stack:
        cur = stack.pop()
        if cur.name in visited:
            continue
        visited.add(cur.name)
        record_file(cur.manifest_path)
        record_file(cur.abs_dir / "package.lock")
        for sf in cur.source_files:
            record_file(sf)
        for ff in cur.ffi_files:
            record_file(ff)
        for dep_name in cur.local_deps:
            dep_info = all_targets.get(dep_name)
            if dep_info is not None and dep_info.name not in visited:
                stack.append(dep_info)

    hasher = hashlib.sha256()
    header = {
        "schema_version": SCHEMA_VERSION,
        "target": target.name,
        "rel_dir": target.rel_dir,
        "profile": profile,
        "flags": list(flags),
    }
    hasher.update(json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    for key in sorted(file_hashes):
        hasher.update(b"\0")
        hasher.update(key.encode("utf-8"))
        hasher.update(b"=")
        hasher.update(file_hashes[key].encode("ascii"))

    return hasher.hexdigest(), dict(sorted(file_hashes.items()))


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        with tmp_path.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    data = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    _atomic_write_bytes(path, data)


def _target_cache_dir(cache_dir: Path, target_name: str) -> Path:
    return cache_dir / "targets" / _safe_cache_name(target_name)


def _verify_cache_entry(
    target_cache_dir: Path,
    target_name: str,
    expected_hash: str,
) -> tuple[bool, str, dict[str, Any] | None]:
    manifest_path = target_cache_dir / "manifest.json"
    artifact_path = target_cache_dir / "artifact.bin"
    if not manifest_path.is_file():
        return False, "missing manifest.json", None
    try:
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, f"corrupt manifest.json: {exc}", None
    if not isinstance(manifest_data, dict):
        return False, "manifest.json is not an object", None
    if manifest_data.get("schema_version") != SCHEMA_VERSION:
        return False, "manifest schema_version mismatch", manifest_data
    if manifest_data.get("target") != target_name:
        return False, "manifest target mismatch", manifest_data
    if manifest_data.get("input_hash") != expected_hash:
        return False, "input hash mismatch", manifest_data
    if not artifact_path.is_file():
        return False, "missing artifact.bin", manifest_data
    try:
        actual_size = artifact_path.stat().st_size
    except OSError as exc:
        return False, f"unreadable artifact.bin: {exc}", manifest_data
    expected_size = manifest_data.get("artifact_size_bytes")
    if isinstance(expected_size, bool) or expected_size != actual_size:
        return False, "artifact size mismatch", manifest_data
    try:
        actual_sha = _sha256_file(artifact_path)
    except OSError as exc:
        return False, f"failed hashing artifact.bin: {exc}", manifest_data
    expected_sha = manifest_data.get("artifact_sha256")
    if not isinstance(expected_sha, str) or expected_sha != actual_sha:
        return False, "artifact sha256 mismatch", manifest_data
    return True, "cache hit", manifest_data


def clean_cache(cache_dir: Path | str) -> bool:
    """Remove ``cache_dir`` recursively if it exists. Return True if removed."""
    path = Path(cache_dir)
    if path.exists():
        shutil.rmtree(path)
        return True
    return False


def _resolve_timeout_seconds(
    timeout_seconds: float | None = None,
    env: Mapping[str, str] | None = None,
) -> float:
    """Resolve the per-invocation Blood build timeout in seconds."""
    if timeout_seconds is not None and timeout_seconds > 0:
        return float(timeout_seconds)
    effective_env: Mapping[str, str] = os.environ if env is None else env
    raw = effective_env.get(BLOOD_BUILD_TIMEOUT_ENV_VAR, "").strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = 0.0
        if parsed > 0:
            return parsed
    return DEFAULT_BLOOD_BUILD_TIMEOUT_SECONDS


def _resolve_lock_stale_seconds(
    stale_seconds: float | None = None,
    env: Mapping[str, str] | None = None,
) -> float:
    """Resolve stale lock age threshold in seconds."""
    if stale_seconds is not None and stale_seconds > 0:
        return float(stale_seconds)
    effective_env: Mapping[str, str] = os.environ if env is None else env
    raw = effective_env.get(BLOOD_LOCK_STALE_ENV_VAR, "").strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = 0.0
        if parsed > 0:
            return parsed
    return DEFAULT_BLOOD_LOCK_STALE_SECONDS


def _pid_is_alive(pid: int) -> bool:
    """Return True if ``pid`` appears to reference a live process."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        process_query_limited_information = 0x1000
        still_active = 259
        error_access_denied = 5
        error_invalid_parameter = 87

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            err = kernel32.GetLastError()
            if err == error_access_denied:
                return True
            if err == error_invalid_parameter:
                return False
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == still_active
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _is_lock_stale(
    lock_path: Path,
    stale_seconds: float,
    *,
    now: float | None = None,
) -> bool:
    """Return True if ``lock_path`` belongs to a dead PID or exceeds ``stale_seconds``."""
    current = time.time() if now is None else now
    try:
        stat = lock_path.stat()
    except OSError:
        return False
    if (current - stat.st_mtime) >= stale_seconds:
        return True
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if isinstance(payload, Mapping):
        pid = payload.get("pid")
        if isinstance(pid, int) and not isinstance(pid, bool) and not _pid_is_alive(pid):
            return True
    return False


def _acquire_target_build_lock(
    target_cache_dir: Path,
    *,
    stale_seconds: float | None = None,
) -> tuple[bool, Path | None, str]:
    """Acquire an exclusive per-target cache build lock, reclaiming stale locks."""
    target_cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = target_cache_dir / _BUILD_LOCK_FILENAME
    resolved_stale = _resolve_lock_stale_seconds(stale_seconds)

    for attempt in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if attempt == 0 and _is_lock_stale(lock_path, resolved_stale):
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    return False, None, f"failed reclaiming stale lock: {lock_path}"
                continue
            return False, None, f"build lock held by active process: {lock_path}"
        else:
            try:
                payload = json.dumps({"pid": os.getpid(), "created_at": time.time()}).encode("utf-8")
                os.write(fd, payload)
            finally:
                os.close(fd)
            return True, lock_path, "acquired"

    return False, None, f"build lock held by active process: {lock_path}"


def _release_target_build_lock(lock_path: Path | None) -> None:
    """Release a previously acquired build lock file."""
    if lock_path is None:
        return
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def _default_blood_runner(
    target: TargetInfo,
    workspace_root: Path,
    artifact_path: Path,
    profile: str,
    flags: tuple[str, ...],
    *,
    timeout_seconds: float | None = None,
) -> tuple[int, str, str]:
    del workspace_root, artifact_path
    from fractalpus.native_cutover.blood_path import locate_blood

    blood_bin = locate_blood()
    if blood_bin is None:
        return 127, "", "blood compiler binary not found"

    cmd = [str(blood_bin), "build", *flags]
    if profile == "release" and "--release" not in flags:
        cmd.append("--release")

    effective_timeout = _resolve_timeout_seconds(timeout_seconds)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(target.abs_dir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=effective_timeout,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        return 124, out, f"blood build timed out after {effective_timeout}s"
    return proc.returncode, proc.stdout, proc.stderr


def _normalize_runner_result(raw: Any) -> tuple[int, str, str, bytes | None]:
    if isinstance(raw, int):
        return raw, "", "", None
    if isinstance(raw, tuple) and len(raw) >= 3:
        return int(raw[0]), str(raw[1]), str(raw[2]), None
    if isinstance(raw, Mapping):
        rc = int(raw.get("returncode", 0))
        stdout = str(raw.get("stdout", ""))
        stderr = str(raw.get("stderr", ""))
        artifact_bytes = raw.get("artifact_bytes")
        if artifact_bytes is not None and not isinstance(artifact_bytes, bytes):
            artifact_bytes = bytes(artifact_bytes)
        return rc, stdout, stderr, artifact_bytes
    return 0, "", "", None


def _resolve_selected_targets(
    all_targets: Mapping[str, TargetInfo],
    requested: Sequence[str] | None,
) -> tuple[list[TargetInfo], list[str]]:
    if not requested:
        return [all_targets[name] for name in sorted(all_targets)], []

    by_rel_dir: dict[str, TargetInfo] = {
        _normalize_rel_dir(info.rel_dir): info for info in all_targets.values()
    }
    selected: list[TargetInfo] = []
    seen: set[str] = set()
    errors: list[str] = []

    for item in requested:
        info = all_targets.get(item) or by_rel_dir.get(_normalize_rel_dir(item))
        if info is None:
            errors.append(f"unknown target: {item}")
            continue
        if info.name not in seen:
            seen.add(info.name)
            selected.append(info)
    return selected, errors


def incremental_build(
    workspace_root: Path | str | None = None,
    targets: Sequence[str] | None = None,
    *,
    cache_dir: Path | str | None = None,
    profile: str = "debug",
    flags: Sequence[str] | None = (),
    check_only: bool = False,
    clean: bool = False,
    runner: Callable[..., Any] | None = None,
) -> BuildCacheReceipt:
    """Run an incremental content-addressed build across selected Blood targets."""
    t0 = time.perf_counter()
    repo_root, ws_root = resolve_repo_root(workspace_root)
    resolved_cache_dir = resolve_cache_dir(repo_root, cache_dir=cache_dir)
    flags_tuple = tuple(flags) if flags else ()

    if clean:
        clean_cache(resolved_cache_dir)

    all_targets = discover_targets(ws_root)
    selected, errors = _resolve_selected_targets(all_targets, targets)
    if errors:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return BuildCacheReceipt(
            schema_version=SCHEMA_VERSION,
            workspace_root=str(ws_root),
            cache_dir=str(resolved_cache_dir),
            profile=profile,
            cache_hit=False,
            elapsed_ms=elapsed_ms,
            input_hash="",
            targets_skipped=[],
            targets_rebuilt=[],
            targets=[],
            errors=errors,
        )

    target_hashes: list[tuple[str, str]] = []
    hash_by_target: dict[str, str] = {}
    for info in selected:
        try:
            t_hash, _ = compute_target_input_hash(
                ws_root,
                info,
                all_targets,
                profile=profile,
                flags=flags_tuple,
            )
        except OSError as exc:
            errors.append(f"failed hashing inputs for {info.name}: {exc}")
            continue
        hash_by_target[info.name] = t_hash
        target_hashes.append((info.name, t_hash))

    if errors:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return BuildCacheReceipt(
            schema_version=SCHEMA_VERSION,
            workspace_root=str(ws_root),
            cache_dir=str(resolved_cache_dir),
            profile=profile,
            cache_hit=False,
            elapsed_ms=elapsed_ms,
            input_hash="",
            targets_skipped=[],
            targets_rebuilt=[],
            targets=[],
            errors=errors,
        )

    overall_hasher = hashlib.sha256()
    for t_name, t_hash in sorted(target_hashes):
        overall_hasher.update(f"{t_name}={t_hash}\n".encode())
    overall_hash = overall_hasher.hexdigest()

    build_runner = _default_blood_runner if runner is None else runner
    targets_skipped: list[str] = []
    targets_rebuilt: list[str] = []
    results: list[TargetBuildResult] = []

    for info in selected:
        t_start = time.perf_counter()
        expected_hash = hash_by_target[info.name]
        t_cache_dir = _target_cache_dir(resolved_cache_dir, info.name)
        manifest_path = t_cache_dir / "manifest.json"
        artifact_path = t_cache_dir / "artifact.bin"

        is_hit, reason, _ = _verify_cache_entry(t_cache_dir, info.name, expected_hash)
        if is_hit:
            targets_skipped.append(info.name)
            results.append(
                TargetBuildResult(
                    target=info.name,
                    input_hash=expected_hash,
                    cache_hit=True,
                    rebuilt=False,
                    status="hit",
                    elapsed_ms=round((time.perf_counter() - t_start) * 1000.0, 3),
                    artifact_path=str(artifact_path),
                    manifest_path=str(manifest_path),
                    reason=reason,
                )
            )
            continue

        if check_only:
            targets_rebuilt.append(info.name)
            results.append(
                TargetBuildResult(
                    target=info.name,
                    input_hash=expected_hash,
                    cache_hit=False,
                    rebuilt=False,
                    status="stale",
                    elapsed_ms=round((time.perf_counter() - t_start) * 1000.0, 3),
                    artifact_path=str(artifact_path) if artifact_path.is_file() else None,
                    manifest_path=str(manifest_path) if manifest_path.is_file() else None,
                    reason=reason,
                )
            )
            continue

        t_cache_dir.mkdir(parents=True, exist_ok=True)
        locked, lock_path, lock_reason = _acquire_target_build_lock(t_cache_dir)
        if not locked:
            err_msg = f"build skipped for {info.name}: {lock_reason}"
            errors.append(err_msg)
            targets_rebuilt.append(info.name)
            results.append(
                TargetBuildResult(
                    target=info.name,
                    input_hash=expected_hash,
                    cache_hit=False,
                    rebuilt=False,
                    status="locked",
                    elapsed_ms=round((time.perf_counter() - t_start) * 1000.0, 3),
                    artifact_path=None,
                    manifest_path=None,
                    reason=lock_reason,
                    returncode=75,
                    stdout="",
                    stderr=lock_reason,
                )
            )
            continue

        try:
            raw_res = build_runner(info, ws_root, artifact_path, profile, flags_tuple)
        finally:
            _release_target_build_lock(lock_path)
        rc, stdout, stderr, artifact_bytes = _normalize_runner_result(raw_res)

        if rc != 0:
            err_msg = f"build failed for {info.name} (rc={rc}): {(stderr or stdout).strip()}"
            errors.append(err_msg)
            targets_rebuilt.append(info.name)
            results.append(
                TargetBuildResult(
                    target=info.name,
                    input_hash=expected_hash,
                    cache_hit=False,
                    rebuilt=True,
                    status="error",
                    elapsed_ms=round((time.perf_counter() - t_start) * 1000.0, 3),
                    artifact_path=None,
                    manifest_path=None,
                    reason=reason,
                    returncode=rc,
                    stdout=stdout,
                    stderr=stderr,
                )
            )
            continue

        if artifact_bytes is not None:
            _atomic_write_bytes(artifact_path, artifact_bytes)
        elif not artifact_path.is_file():
            receipt_bytes = json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "target": info.name,
                    "rel_dir": info.rel_dir,
                    "input_hash": expected_hash,
                    "profile": profile,
                    "flags": list(flags_tuple),
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            _atomic_write_bytes(artifact_path, receipt_bytes)

        artifact_sha = _sha256_file(artifact_path)
        artifact_size = artifact_path.stat().st_size
        manifest_payload = {
            "schema_version": SCHEMA_VERSION,
            "target": info.name,
            "rel_dir": info.rel_dir,
            "input_hash": expected_hash,
            "profile": profile,
            "flags": list(flags_tuple),
            "artifact_sha256": artifact_sha,
            "artifact_size_bytes": artifact_size,
        }
        _atomic_write_json(manifest_path, manifest_payload)
        targets_rebuilt.append(info.name)
        results.append(
            TargetBuildResult(
                target=info.name,
                input_hash=expected_hash,
                cache_hit=False,
                rebuilt=True,
                status="rebuilt",
                elapsed_ms=round((time.perf_counter() - t_start) * 1000.0, 3),
                artifact_path=str(artifact_path),
                manifest_path=str(manifest_path),
                reason=reason,
                returncode=rc,
                stdout=stdout,
                stderr=stderr,
            )
        )

    cache_hit = bool(selected) and not errors and not targets_rebuilt
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return BuildCacheReceipt(
        schema_version=SCHEMA_VERSION,
        workspace_root=str(ws_root),
        cache_dir=str(resolved_cache_dir),
        profile=profile,
        cache_hit=cache_hit,
        elapsed_ms=elapsed_ms,
        input_hash=overall_hash,
        targets_skipped=targets_skipped,
        targets_rebuilt=targets_rebuilt,
        targets=results,
        errors=errors,
    )
