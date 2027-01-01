"""Canary-shielded ``<3-min`` local self-upgrade from a verified local ``main`` checkout.

Zero hardcoded usernames or machine-local paths. Passes ``CREATE_NO_WINDOW`` on every
Windows subprocess call. Reuses ``fractalpus.plugin_recovery`` for atomic copy-slot
rotation/rollback and ``fractalpus.hook_isolation_canary`` for 5/5 isolated hook checks,
plus an in-module native-enabled deny-parity canary.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from fractalpus.fs_atomic import atomic_replace_with_retry
from fractalpus.fs_atomic import atomic_write_bytes as _fs_atomic_write_bytes
from fractalpus.hook_isolation_canary import (
    audit_hooks_pure_stdlib,
    run_hook_isolation_canary,
)
from fractalpus.plugin_recovery import (
    RUNTIME_STATE_DIRS,
    activate_staged_plugin,
    backup_path,
    evict_shadow_plugin_dirs,
    is_link,
    plugin_lock,
    plugin_state_dir,
    quarantine_and_restore,
    staging_path,
)
from fractalpus.subprocess_utils import (
    build_powershell_command,
    windows_silent_subprocess_kwargs,
)

_NO_WINDOW_FLAGS: int = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
_SCHEMA_VERSION = "1.0"
_WHEEL_INSTALL_META_FILENAME = ".fractalpus_wheel_meta.json"
_RECEIPT_REL_PATH = Path(".ops") / "rsi" / "host_upgrade_receipts.jsonl"
_WHEEL_CACHE_REL_PATH = Path(".ops") / "cache" / "wheels"
_BUS_INBOX_REL_PATH = Path(".ops") / "bus_inbox"
DEFAULT_UPGRADE_BUDGET_SECONDS: float = 180.0
_INSTALL_MARKER_FILE = ".fractalpus-managed"
_DEFAULT_SHARED_DB_NAME = "fractalpus-native.db"

_PLUGIN_COPY_WHITELIST_DIRS: frozenset[str] = frozenset(
    {
        "fractalpus",
        "hooks",
        "scripts",
        "pcp",
        "skills",
        "mcp_server",
        "assets",
        "rules",
        "schemas",
        "templates",
        "examples",
        ".claude-plugin",
        ".codex-plugin",
    }
)
_PLUGIN_COPY_WHITELIST_FILES: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "plugin.json",
        "fractalpus.config.json",
        "fractalpus.config.schema.json",
        "hooks.json",
        "mcp_config.json",
        "README.md",
        "LICENSE",
        "CHANGELOG.md",
        "AGENTS.md",
        "llms.txt",
    }
)
_PLUGIN_COPY_CORE_DOCS: tuple[str, ...] = (
    "docs/AGENT-SETUP.md",
    "docs/CAPABILITIES-AND-ROADMAP.md",
    "docs/ARCHITECTURE.md",
    "docs/GHOST-HANDS.md",
)
_PLUGIN_COPY_EXCLUDES: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        ".github",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "dist",
        "build",
        "target",
        "tests",
        "benchmarks",
    }
)
PLUGIN_COPY_EXCLUDED_DIRS: frozenset[str] = _PLUGIN_COPY_EXCLUDES | frozenset(
    {
        "worktrees",
        ".worktrees",
        "crates",
        "fractalpus-native",
        ".fractalpus-plugin-state",
    }
)
_PLUGIN_COPY_EXCLUDE_SUFFIXES: frozenset[str] = frozenset({".pyc", ".pyo", ".pyd"})


def _is_malformed_entry_name(name: str) -> bool:
    """Reject empty, traversal, control-char, or Windows-invalid/PUA-colon names."""
    if not name or name in (".", ".."):
        return True
    if name.endswith((" ", ".")):
        return True
    for ch in name:
        code = ord(ch)
        if code < 0x20 or ch in ':<>"|?*' or 0xE000 <= code <= 0xF8FF:
            return True
    return False
_VERSION_IN_PYPROJECT_RE = re.compile(r'^\s*version\s*=\s*"([^"]+)"\s*$', re.MULTILINE)
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SEMVER_PARSE_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)
_BARE_LEADING_PYTHON_RE = re.compile(
    r"^(\s*)(?:python(?:\d+(?:\.\d+)*)?)(?:\.exe)?(?=\s+|$)",
    re.IGNORECASE,
)
_PYTHON_EXE_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?|py)(?:\.exe)?$", re.IGNORECASE)
_FRACTALPUS_EXE_RE = re.compile(r"^fractalpus(?:\.(?:exe|cmd|bat))?$", re.IGNORECASE)
_PYTHON_VALUE_FLAGS: frozenset[str] = frozenset({"-X", "-W", "-Q"})
_PYTHON_BOOL_FLAGS_RE = re.compile(r"^-[bBdEhiIOqRsSuvVx]+$")
_NATIVE_FALLBACK_STDERR_TOKENS: tuple[str, ...] = (
    "native hook rejected",
    "native hook execution failed",
    "native hook non-zero exit",
    "native hook invalid json",
    "native hook invalid response",
    "native hook path error",
    "native hook hash error",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


_NUL_CANARY_TEXT_SUFFIXES: frozenset[str] = frozenset({".py", ".json", ".toml", ".md", ".blood"})


def _copy_file_durable(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    follow_symlinks: bool = True,
) -> str:
    """Copy a file and ``fsync`` its bytes to disk before returning.

    Designed as a drop-in ``copy_function`` for ``shutil.copytree`` so staged
    plugin files, backups, and quarantines are durable on NTFS/APFS/ext4 before
    any directory swap or rename (mitigating BSOD/power-loss zero-filled extents).
    """
    src_path = Path(src)
    dst_path = Path(dst)
    if dst_path.is_dir():
        dst_path = dst_path / src_path.name
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with src_path.open("rb") as in_fh, dst_path.open("wb") as out_fh:
        shutil.copyfileobj(in_fh, out_fh, length=65536)
        out_fh.flush()
        os.fsync(out_fh.fileno())
    shutil.copystat(src_path, dst_path, follow_symlinks=follow_symlinks)
    return str(dst_path)


def _tree_has_nul_text_files(root: Path) -> list[str]:
    """Return sorted relative paths of critical text files containing NUL bytes.

    Detects post-BSOD / power-loss NTFS unwritten extents (zero-filled files)
    while skipping ``RUNTIME_STATE_DIRS`` (e.g. ``.ops``) and build/cache dirs.
    """
    corrupted: list[str] = []
    if not root.is_dir():
        return corrupted
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        if rel_dir == Path("."):
            dirnames[:] = [
                d for d in dirnames if d not in RUNTIME_STATE_DIRS and d not in _PLUGIN_COPY_EXCLUDES
            ]
        else:
            dirnames[:] = [d for d in dirnames if d not in _PLUGIN_COPY_EXCLUDES]
        for fname in filenames:
            if Path(fname).suffix.lower() not in _NUL_CANARY_TEXT_SUFFIXES:
                continue
            fpath = Path(dirpath) / fname
            try:
                with fpath.open("rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        if b"\x00" in chunk:
                            corrupted.append(fpath.relative_to(root).as_posix())
                            break
            except OSError:
                corrupted.append(fpath.relative_to(root).as_posix())
    corrupted.sort()
    return corrupted


def _atomic_write_bytes(dest: Path, data: bytes, *, make_executable: bool = False) -> None:
    if make_executable and os.name != "nt":
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=str(dest.parent),
                prefix=f".{dest.name}.",
                suffix=".tmp",
                delete=False,
            ) as tf:
                tmp_path = Path(tf.name)
                tf.write(data)
                tf.flush()
                os.fsync(tf.fileno())
            os.chmod(tmp_path, 0o755)
            atomic_replace_with_retry(tmp_path, dest)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        return
    try:
        _fs_atomic_write_bytes(dest, data)
    except OSError as replace_exc:
        if not _is_dir_lock_error(replace_exc):
            raise
        # Windows WinError 32: if destination is locked with identical bytes, leave it in place.
        if dest.is_file() and _sha256_file(dest) == hashlib.sha256(data).hexdigest().lower():
            return
        raise


def _atomic_copy_file(src: Path, dest: Path, *, make_executable: bool = False) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dest.parent),
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            with src.open("rb") as in_fh:
                shutil.copyfileobj(in_fh, tf, length=65536)
            tf.flush()
            os.fsync(tf.fileno())
        if make_executable and os.name != "nt":
            os.chmod(tmp_path, 0o755)
        try:
            atomic_replace_with_retry(tmp_path, dest)
        except OSError as replace_exc:
            if not _is_dir_lock_error(replace_exc):
                raise
            # Windows WinError 32: if destination is locked with identical bytes, leave it in place.
            if dest.is_file() and _sha256_file(dest) == _sha256_file(src):
                return
            raise
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _run_git(
    repo_root: Path,
    *git_args: str,
    timeout: float = 15.0,
    retries: int = 0,
) -> subprocess.CompletedProcess[str]:
    """Run a git subprocess with a bounded 15s default timeout and fail-fast retries=0."""
    attempts = max(1, int(retries) + 1)
    for attempt in range(attempts):
        try:
            return subprocess.run(
                ["git", *git_args],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
                creationflags=_NO_WINDOW_FLAGS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            if attempt + 1 >= attempts:
                raise
    raise AssertionError("unreachable")


def is_fractalpus_source_checkout(repo_root: Path | str | None) -> bool:
    """Return True if ``repo_root`` is a Fractalpus source checkout (not a downstream consumer repo)."""
    if repo_root is None:
        return False
    root = Path(repo_root)
    if (root / "fractalpus" / "__init__.py").is_file():
        pyproject = root / "pyproject.toml"
        if pyproject.is_file():
            try:
                py_text = pyproject.read_text(encoding="utf-8-sig")
                if re.search(r'(?mi)^\s*name\s*=\s*["\']fractalpus["\']\s*$', py_text):
                    return True
            except (OSError, UnicodeDecodeError):
                pass
        git_entry = root / ".git"
        git_config: Path | None = None
        if git_entry.is_dir():
            git_config = git_entry / "config"
        elif git_entry.is_file():
            try:
                text = git_entry.read_text(encoding="utf-8", errors="replace").strip()
                if text.lower().startswith("gitdir:"):
                    gitdir_raw = text.split(":", 1)[1].strip()
                    gitdir = Path(gitdir_raw)
                    if not gitdir.is_absolute():
                        gitdir = (root / gitdir).resolve()
                    commondir_file = gitdir / "commondir"
                    if commondir_file.is_file():
                        cd_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                        cd_path = Path(cd_raw)
                        if not cd_path.is_absolute():
                            cd_path = (gitdir / cd_path).resolve()
                        git_config = cd_path / "config"
                    else:
                        git_config = gitdir / "config"
            except OSError:
                git_config = None
        if git_config is not None and git_config.is_file():
            try:
                if "josh-p-dev/fractalpus" in git_config.read_text(
                    encoding="utf-8", errors="replace"
                ).lower():
                    return True
            except OSError:
                pass
    plugin_json = root / "plugin.json"
    if plugin_json.is_file():
        try:
            data = json.loads(plugin_json.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                name = str(data.get("name") or "").strip().lower()
                if name == "fractalpus":
                    return True
        except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
            pass
    return False


def _resolve_installed_fractalpus_version() -> str:
    """Resolve the real activated Fractalpus plugin/package version (never '0.0.0' if known)."""
    try:
        plugin_json = _default_plugins_dir() / "fractalpus" / "plugin.json"
        if plugin_json.is_file():
            data = json.loads(plugin_json.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                ver = str(data.get("version") or "").strip().lstrip("vV")
                if ver and ver != "0.0.0":
                    return ver
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
        pass
    try:
        import fractalpus

        ver = str(getattr(fractalpus, "__version__", "") or "").strip().lstrip("vV")
        if ver and ver != "0.0.0":
            return ver
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        import importlib.metadata

        ver = str(importlib.metadata.version("fractalpus") or "").strip().lstrip("vV")
        if ver and ver != "0.0.0":
            return ver
    except Exception:  # noqa: BLE001, S110
        pass
    return "0.0.0"


def _read_repo_version(repo_root: Path) -> str:
    if is_fractalpus_source_checkout(repo_root):
        plugin_json = repo_root / "plugin.json"
        if plugin_json.is_file():
            try:
                data = json.loads(plugin_json.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    ver = str(data.get("version") or "").strip().lstrip("vV")
                    if ver and ver != "0.0.0":
                        return ver
            except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
                pass
        pyproject = repo_root / "pyproject.toml"
        if pyproject.is_file():
            try:
                text = pyproject.read_text(encoding="utf-8-sig")
                match = _VERSION_IN_PYPROJECT_RE.search(text)
                if match:
                    ver = match.group(1).strip().lstrip("vV")
                    if ver and ver != "0.0.0":
                        return ver
            except (OSError, UnicodeDecodeError):
                pass
    return _resolve_installed_fractalpus_version()


def _default_plugins_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins"


def _default_native_stage_dirs(repo_root: Path) -> list[Path]:
    candidates: list[Path] = [
        repo_root / ".ops" / "native",
        _default_plugins_dir() / "fractalpus" / ".ops" / "native",
    ]
    try:
        from fractalpus.commands.cli_cells.upgrade_github_cell import (
            _find_wheel_plugin_root,
        )

        wheel_root = _find_wheel_plugin_root()
        if wheel_root is not None:
            candidates.append(wheel_root / ".ops" / "native")
    except Exception:  # noqa: BLE001, S110
        pass
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) if local_app else Path.home() / "AppData" / "Local"
        candidates.append(base / "fractalpus" / "bin")
    else:
        candidates.append(Path.home() / ".local" / "bin")
    seen: set[str] = set()
    dirs: list[Path] = []
    for cand in candidates:
        key = os.path.normcase(os.path.abspath(str(cand)))
        if key not in seen:
            seen.add(key)
            dirs.append(cand)
    return dirs


def _native_binary_name() -> str:
    return "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"


def _parse_semver_tuple(raw: str | None) -> tuple[int, int, int, int] | None:
    """Parse ``[v]X.Y.Z[-pre][+build]`` into ``(major, minor, patch, is_release)``."""
    text = str(raw or "").strip()
    if not text:
        return None
    match = _SEMVER_PARSE_RE.match(text)
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    is_release = 0 if match.group(4) else 1
    return (major, minor, patch, is_release)


def _is_proven_older_version(proc_ver: str, target_ver: str) -> bool:
    """Return True only when ``proc_ver`` is strictly and unambiguously older than ``target_ver``."""
    p_tuple = _parse_semver_tuple(proc_ver)
    t_tuple = _parse_semver_tuple(target_ver)
    if p_tuple is None or t_tuple is None:
        return False
    if p_tuple[:3] != t_tuple[:3]:
        return p_tuple[:3] < t_tuple[:3]
    # Same major.minor.patch: prerelease < final release; two prereleases are ambiguous.
    return p_tuple[3] == 0 and t_tuple[3] == 1


def _split_cmdline_tokens(cmdline: str) -> list[str]:
    text = str(cmdline or "").strip()
    if not text:
        return []
    try:
        raw_tokens = shlex.split(text, posix=(os.name != "nt"))
    except ValueError:
        raw_tokens = text.split()
    return [tok.strip().strip('"').strip("'") for tok in raw_tokens if tok.strip().strip('"').strip("'")]


def _exe_basename_lower(token: str) -> str:
    return token.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _is_exact_mcp_serve_cmdline(cmdline: str) -> bool:
    """Match only real ``fractalpus mcp serve`` or ``python -m fractalpus mcp serve`` invocations."""
    tokens = _split_cmdline_tokens(cmdline)
    if len(tokens) < 3:
        return False
    exe_name = _exe_basename_lower(tokens[0])
    if _FRACTALPUS_EXE_RE.match(exe_name):
        return tokens[1].lower() == "mcp" and tokens[2].lower() == "serve"
    if _PYTHON_EXE_RE.match(exe_name):
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "-m":
                return (
                    idx + 3 < len(tokens)
                    and tokens[idx + 1].lower() == "fractalpus"
                    and tokens[idx + 2].lower() == "mcp"
                    and tokens[idx + 3].lower() == "serve"
                )
            if tok in _PYTHON_VALUE_FLAGS:
                idx += 2
                continue
            if tok.startswith(("-X", "-W", "-Q")) and len(tok) > 2:
                idx += 1
                continue
            if _PYTHON_BOOL_FLAGS_RE.match(tok):
                idx += 1
                continue
            return False
    return False


def _read_tail_lines(path: Path, *, max_bytes: int = 512 * 1024) -> list[str]:
    """Read at most the last ``max_bytes`` of a text file with bounded memory."""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # discard partial first line
            raw = fh.read()
        return raw.decode("utf-8-sig", errors="replace").splitlines()
    except OSError:
        return []


def _read_last_receipt_sha(repo_root: Path, *, require_native_rebuilt: bool = False) -> str | None:
    receipt_file = repo_root / _RECEIPT_REL_PATH
    if not receipt_file.is_file():
        return None
    last_sha: str | None = None
    for line in _read_tail_lines(receipt_file):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not (isinstance(row, dict) and row.get("ok") is True):
            continue
        if require_native_rebuilt:
            if row.get("native_rebuilt") is not True:
                continue
            native_sha = str(row.get("native_sha256") or "").strip()
            if not _HEX64_RE.match(native_sha):
                continue
        sha = str(row.get("merge_commit_sha") or "").strip()
        if sha:
            last_sha = sha
    return last_sha


def _append_receipt(receipt_path: Path, receipt: dict[str, Any]) -> bool:
    try:
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(receipt, separators=(",", ":")) + "\n"
        with receipt_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
        return True
    except OSError as exc:
        print(
            f"[local-upgrade] WARNING: failed to append receipt {receipt_path}: {exc}",
            file=sys.stderr,
        )
        return False


def verify_local_main(repo_root: Path | str, *, require_main: bool = True) -> dict[str, Any]:
    """Verify git repo, resolve HEAD commit SHA, branch name, and package version.

    Refuses non-``main`` branches when ``require_main=True``.
    """
    root = Path(repo_root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Repository root does not exist: {root}")

    top_proc = _run_git(root, "rev-parse", "--show-toplevel")
    if top_proc.returncode != 0:
        detail = (top_proc.stderr or top_proc.stdout or "").strip()
        raise ValueError(f"Not a git repository: {root} ({detail})")

    branch_proc = _run_git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if branch_proc.returncode != 0:
        detail = (branch_proc.stderr or branch_proc.stdout or "").strip()
        raise ValueError(f"Failed to resolve git branch in {root}: {detail}")
    branch = branch_proc.stdout.strip()

    if require_main and branch != "main":
        raise ValueError(
            f"Refusing local self-upgrade from branch {branch!r}; expected 'main'."
        )

    sha_proc = _run_git(root, "rev-parse", "HEAD")
    if sha_proc.returncode != 0:
        detail = (sha_proc.stderr or sha_proc.stdout or "").strip()
        raise ValueError(f"Failed to resolve HEAD commit SHA in {root}: {detail}")
    merge_commit_sha = sha_proc.stdout.strip()
    if not merge_commit_sha:
        raise ValueError(f"Empty HEAD commit SHA in {root}")

    status_proc = _run_git(root, "status", "--porcelain")
    raw_dirty = bool(status_proc.returncode == 0 and status_proc.stdout.strip())
    is_source = is_fractalpus_source_checkout(root)
    # Downstream consumer repos must never fail on their own dirty application working tree.
    dirty = raw_dirty if is_source else False
    version = _read_repo_version(root)
    return {
        "repo_root": str(root),
        "branch": branch,
        "merge_commit_sha": merge_commit_sha,
        "short_sha": merge_commit_sha[:8],
        "version": version,
        "dirty": dirty,
        "consumer_dirty": raw_dirty if not is_source else False,
        "is_source_checkout": is_source,
    }


def build_wheel_once(
    repo_root: Path | str,
    wheel_dir: Path | str,
    *,
    python_exe: str | None = None,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Build a single wheel once via ``pip wheel --no-deps --no-build-isolation``.

    Uses an isolated per-invocation temporary ``build-base`` and ``bdist-dir``
    via ``DIST_EXTRA_CONFIG`` so concurrent or interrupted builds on Windows
    never collide on ``build\\bdist.win-amd64\\wheel\\*.dist-info`` (WinError 183).
    """
    root = Path(repo_root).expanduser().resolve()
    out_dir = Path(wheel_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    exe = str(python_exe or sys.executable)

    before = {p.name for p in out_dir.glob("*.whl")}
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="fractalpus-wheel-build-") as build_tmp:
        build_base = Path(build_tmp) / "build"
        bdist_dir = Path(build_tmp) / "bdist"
        build_base.mkdir(parents=True, exist_ok=True)
        bdist_dir.mkdir(parents=True, exist_ok=True)
        extra_cfg = Path(build_tmp) / "dist_extra.cfg"
        extra_cfg.write_text(
            f"[build]\nbuild-base = {build_base}\n\n[bdist_wheel]\nbdist-dir = {bdist_dir}\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["DIST_EXTRA_CONFIG"] = str(extra_cfg)
        proc = subprocess.run(
            [
                exe,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--no-build-isolation",
                "--wheel-dir",
                str(out_dir),
                str(root),
            ],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    elapsed_s = round(time.perf_counter() - t0, 3)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise RuntimeError(f"pip wheel failed (rc={proc.returncode}): {detail}")

    all_wheels = sorted(out_dir.glob("*.whl"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
    new_wheels = [p for p in all_wheels if p.name not in before]
    selected = new_wheels[0] if new_wheels else (all_wheels[0] if all_wheels else None)
    if selected is None or not selected.is_file():
        raise RuntimeError(f"pip wheel succeeded but produced no .whl in {out_dir}")

    return {
        "wheel_path": selected,
        "wheel_name": selected.name,
        "wheel_sha256": _sha256_file(selected),
        "elapsed_s": elapsed_s,
    }


def _is_windows_apps_stub(candidate: str | Path) -> bool:
    parts = [p.lower() for p in Path(str(candidate)).parts]
    return "windowsapps" in parts


def _has_pyvenv_cfg(exe: Path) -> bool:
    """Return True when ``exe`` belongs to a real virtual environment (has ``pyvenv.cfg``)."""
    try:
        return (exe.parent / "pyvenv.cfg").is_file() or (exe.parent.parent / "pyvenv.cfg").is_file()
    except OSError:
        return False


def _has_uv_python_cache_parts(path_obj: Path) -> bool:
    """Return True if consecutive lowercased path parts contain ``('uv', 'python')``."""
    parts = [p.lower() for p in path_obj.parts]
    return any(parts[i] == "uv" and parts[i + 1] == "python" for i in range(len(parts) - 1))


def _has_pep668_marker_near_python(exe: Path) -> bool:
    """Return True if a PEP 668 ``EXTERNALLY-MANAGED`` marker exists near ``exe``."""
    exe_dir = exe.parent
    try:
        if (exe_dir / "EXTERNALLY-MANAGED").is_file():
            return True
    except OSError:
        pass
    for prefix in (exe_dir, exe_dir.parent):
        for rel_dir in ("Lib", "lib"):
            try:
                if (prefix / rel_dir / "EXTERNALLY-MANAGED").is_file():
                    return True
            except OSError:
                pass
        for lib_dir_name in ("lib", "lib64"):
            lib_dir = prefix / lib_dir_name
            try:
                if not lib_dir.is_dir():
                    continue
                for py_dir in lib_dir.glob("python*"):
                    if (py_dir / "EXTERNALLY-MANAGED").is_file():
                        return True
            except OSError:
                pass
    return False


def _is_externally_managed_base_python(exe_path: str | Path) -> bool:
    """Return True for PEP 668 / ``uv``-managed base Pythons (never skipping real venvs)."""
    raw = str(exe_path or "").strip()
    if not raw:
        return False
    p = Path(raw)
    if not p.is_absolute() and len(p.parts) <= 1:
        return False
    if _has_pyvenv_cfg(p):
        return False
    candidates = [p]
    try:
        resolved = Path(os.path.realpath(str(p)))
        if resolved != p:
            if _has_pyvenv_cfg(resolved):
                return False
            candidates.append(resolved)
    except OSError:
        pass
    for candidate in candidates:
        if _has_uv_python_cache_parts(candidate) or _has_pep668_marker_near_python(candidate):
            return True
    return False


def _is_pep668_pip_error(output: str | None) -> bool:
    """Return True if pip output indicates a PEP 668 externally-managed environment error."""
    text = str(output or "").lower()
    return (
        "externally-managed-environment" in text
        or "this environment is externally managed" in text
        or "externally-managed" in text
    )


def _read_configured_interpreters(repo_root: Path | None) -> list[str]:
    out: list[str] = []
    env_val = os.environ.get("FRACTALPUS_LOCAL_PYTHONS", "").strip()
    if env_val:
        for chunk in re.split(r"[,;\r\n]+", env_val):
            cleaned = chunk.strip().strip('"').strip("'")
            if cleaned:
                out.append(cleaned)
    if repo_root is not None:
        for cfg_path in (repo_root / ".ops" / "fractalpus.json", repo_root / "fractalpus.config.json"):
            if not cfg_path.is_file():
                continue
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            for section_key in ("local_upgrade", "upgrade"):
                section = data.get(section_key)
                if isinstance(section, dict):
                    raw_list = section.get("python_interpreters")
                    if isinstance(raw_list, list):
                        for item in raw_list:
                            if isinstance(item, str) and item.strip():
                                out.append(item.strip())
    return out


def _probe_python_interpreter(candidate: str | Path, timeout: float = 5.0) -> str | None:
    if _is_windows_apps_stub(candidate):
        return None
    raw_str = str(candidate).strip()
    if not raw_str:
        return None
    try:
        proc = subprocess.run(
            [
                raw_str,
                "-I",
                "-S",
                "-B",
                "-c",
                "import json, sys; print(json.dumps({'exe': sys.executable, 'ver': list(sys.version_info[:3])}))",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            creationflags=_NO_WINDOW_FLAGS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    try:
        info = json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, ValueError, IndexError):
        return None
    if not isinstance(info, dict):
        return None
    ver = info.get("ver")
    if not isinstance(ver, list) or len(ver) < 2:
        return None
    if (int(ver[0]), int(ver[1])) < (3, 10):
        return None
    exe = str(info.get("exe") or "").strip()
    if not exe or _is_windows_apps_stub(exe):
        return None
    return exe


def _discover_standard_host_pythons() -> list[str]:
    """Discover standard host Python installations beyond ``PATH``/``where.exe``."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(path_obj: Path | str) -> None:
        raw = str(path_obj).strip().strip('"')
        if not raw:
            return
        p = Path(raw)
        try:
            if not p.is_file():
                return
        except OSError:
            return
        key = os.path.normcase(os.path.normpath(str(p)))
        if key not in seen:
            seen.add(key)
            found.append(str(p))

    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["py", "-0p"],
                capture_output=True,
                text=True,
                timeout=5.0,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout:
                for match in re.finditer(
                    r"([A-Za-z]:\\[^\r\n\"]+?python\.exe)",
                    proc.stdout,
                    re.IGNORECASE,
                ):
                    _add(match.group(1).strip())
        except (OSError, subprocess.TimeoutExpired):
            pass

        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        prog_files = os.environ.get("PROGRAMFILES", "").strip()
        user_profile = os.environ.get("USERPROFILE", "").strip()
        prog_data = os.environ.get("PROGRAMDATA", "").strip()

        scan_patterns: list[tuple[Path, str]] = [
            (Path("C:/"), "Python3*/python.exe"),
        ]
        if local_app:
            scan_patterns.append((Path(local_app) / "Programs" / "Python", "Python3*/python.exe"))
        if prog_files:
            scan_patterns.append((Path(prog_files), "Python3*/python.exe"))

        for base_dir, pattern in scan_patterns:
            try:
                if base_dir.is_dir():
                    for candidate in sorted(base_dir.glob(pattern)):
                        _add(candidate)
            except OSError:
                continue

        conda_bases: list[Path] = [Path("C:/"), Path("C:/tools")]
        for env_root in (user_profile, local_app, prog_data):
            if env_root:
                conda_bases.append(Path(env_root))
        for base_dir in conda_bases:
            for conda_name in ("miniconda3", "anaconda3", "Miniforge3", "mambaforge"):
                _add(base_dir / conda_name / "python.exe")
    else:
        for base_dir in (Path("/usr/bin"), Path("/usr/local/bin"), Path("/opt/homebrew/bin")):
            try:
                if base_dir.is_dir():
                    for candidate in sorted(base_dir.glob("python3*")):
                        if re.fullmatch(r"python3(?:\.\d+)*", candidate.name):
                            _add(candidate)
            except OSError:
                continue
        home = Path.home()
        for conda_name in ("miniconda3", "anaconda3", "miniforge3"):
            _add(home / conda_name / "bin" / "python")

    return found


def discover_local_python_interpreters(
    *,
    repo_root: Path | str | None = None,
    extra_interpreters: Sequence[str | Path] | None = None,
    probe_where: bool = True,
) -> list[str]:
    """Discover, probe (>=3.10), filter WindowsApps stubs, and deduplicate local Python binaries."""
    root = Path(repo_root).expanduser().resolve() if repo_root is not None else None
    candidates: list[tuple[str, bool]] = [(sys.executable, True)]

    if extra_interpreters:
        for item in extra_interpreters:
            text = str(item).strip()
            if text:
                candidates.append((text, True))

    for cfg_item in _read_configured_interpreters(root):
        candidates.append((cfg_item, True))

    if probe_where:
        cmd = ["where.exe", "python"] if os.name == "nt" else ["which", "-a", "python3", "python"]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=5.0,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout:
                for line in proc.stdout.splitlines():
                    cleaned = line.strip()
                    if cleaned:
                        candidates.append((cleaned, False))
        except (OSError, subprocess.TimeoutExpired):
            pass
        for std_item in _discover_standard_host_pythons():
            candidates.append((std_item, False))

    discovered: list[str] = []
    seen_canonical: set[str] = set()
    for cand, is_explicit in candidates:
        if _is_windows_apps_stub(cand):
            continue
        if not is_explicit and _is_externally_managed_base_python(cand):
            continue
        resolved_exe = _probe_python_interpreter(cand)
        if resolved_exe is None:
            continue
        if not is_explicit and _is_externally_managed_base_python(resolved_exe):
            continue
        canonical = os.path.normcase(os.path.realpath(resolved_exe))
        if canonical in seen_canonical:
            continue
        seen_canonical.add(canonical)
        discovered.append(os.path.realpath(resolved_exe))
    return discovered


discover_host_python_interpreters = discover_local_python_interpreters


def _is_local_tree_newer_than_wheel(repo_root: Path, wheel_path: Path) -> bool:
    """Return True if local source files are newer than ``wheel_path`` (or on ``OSError``)."""
    try:
        wheel_mtime_ns = wheel_path.stat().st_mtime_ns
    except OSError:
        return True
    for meta_name in ("pyproject.toml", "plugin.json"):
        meta_path = repo_root / meta_name
        if meta_path.is_file():
            try:
                if meta_path.stat().st_mtime_ns > wheel_mtime_ns:
                    return True
            except OSError:
                return True
    pkg_dir = repo_root / "fractalpus"
    if pkg_dir.is_dir():
        try:
            for dirpath, dirnames, filenames in os.walk(pkg_dir):
                dirnames[:] = [d for d in dirnames if d not in _PLUGIN_COPY_EXCLUDES]
                for fname in filenames:
                    if not fname.endswith(".py"):
                        continue
                    fpath = Path(dirpath) / fname
                    if fpath.stat().st_mtime_ns > wheel_mtime_ns:
                        return True
        except OSError:
            return True
    return False


def _read_cached_wheel_info(
    repo_root: Path,
    *,
    merge_commit_sha: str,
    version: str,
    dirty: bool = False,
) -> dict[str, Any] | None:
    """Return cached wheel metadata when HEAD SHA + version match a prior verified build."""
    if dirty or not str(merge_commit_sha or "").strip():
        return None
    cache_dir = repo_root / _WHEEL_CACHE_REL_PATH
    if not cache_dir.is_dir():
        return None
    receipt_file = repo_root / _RECEIPT_REL_PATH
    if not receipt_file.is_file():
        return None
    matched_name: str | None = None
    matched_sha256: str | None = None
    lines = _read_tail_lines(receipt_file)
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not (isinstance(row, dict) and row.get("ok") is True):
            continue
        if row.get("dirty_checkout") is True:
            continue
        if str(row.get("merge_commit_sha") or "").strip() != merge_commit_sha:
            continue
        if str(row.get("version") or "").strip() != version:
            continue
        w_name = str(row.get("wheel_name") or "").strip()
        w_sha = str(row.get("wheel_sha256") or "").strip().lower()
        if w_name and _HEX64_RE.match(w_sha):
            matched_name = w_name
            matched_sha256 = w_sha
            break
    if not matched_name or not matched_sha256:
        return None
    cand = cache_dir / matched_name
    if not cand.is_file():
        return None
    if _sha256_file(cand) != matched_sha256:
        return None
    if _is_local_tree_newer_than_wheel(repo_root, cand):
        return None
    return {
        "wheel_path": cand,
        "wheel_name": cand.name,
        "wheel_sha256": matched_sha256,
        "elapsed_s": 0.0,
        "reused": True,
    }


def _cache_built_wheel(repo_root: Path, wheel_info: dict[str, Any]) -> None:
    """Persist a verified wheel in ``.ops/cache/wheels`` for SHA-keyed reuse."""
    src = Path(wheel_info["wheel_path"])
    if not src.is_file():
        return
    cache_dir = repo_root / _WHEEL_CACHE_REL_PATH
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        dest = cache_dir / src.name
        _atomic_copy_file(src, dest)
    except OSError:
        pass


def ensure_native_binary_on_path(
    binary_path: Path | str | None,
    *,
    target_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Ensure ``fractalpus-native`` resolves cleanly on an active user ``PATH`` directory."""
    bin_name = _native_binary_name()
    src = Path(binary_path).expanduser().resolve() if binary_path is not None else None
    src_sha = _sha256_file(src) if (src is not None and src.is_file()) else ""
    existing_which = shutil.which("fractalpus-native")
    if existing_which:
        which_path = Path(existing_which)
        which_sha = _sha256_file(which_path)
        if not src_sha or which_sha == src_sha:
            return {
                "ok": True,
                "already_on_path": True,
                "which_path": str(which_path),
                "sha256": which_sha,
            }

    if src is None or not src.is_file():
        return {
            "ok": bool(existing_which),
            "already_on_path": bool(existing_which),
            "which_path": existing_which,
            "error": None if existing_which else "native_binary_missing",
        }

    candidates: list[Path] = []
    if target_dir is not None:
        candidates.append(Path(target_dir).expanduser().resolve())
    else:
        path_env = os.environ.get("PATH", "")
        home_norm = os.path.normcase(str(Path.home()))
        for entry in path_env.split(os.pathsep):
            cleaned = entry.strip().strip('"')
            if not cleaned:
                continue
            cand_dir = Path(cleaned)
            if _is_windows_apps_stub(cand_dir):
                continue
            if os.path.normcase(str(cand_dir)).startswith(home_norm) and cand_dir.is_dir():
                candidates.append(cand_dir)
        if os.name == "nt":
            local_app = os.environ.get("LOCALAPPDATA", "").strip()
            base = Path(local_app) if local_app else Path.home() / "AppData" / "Local"
            candidates.append(base / "fractalpus" / "bin")
        else:
            candidates.append(Path.home() / ".local" / "bin")

    seen: set[str] = set()
    for dest_dir in candidates:
        norm = os.path.normcase(str(dest_dir))
        if norm in seen:
            continue
        seen.add(norm)
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_bin = dest_dir / bin_name
            _atomic_copy_file(src, dest_bin, make_executable=True)
            if src_sha:
                _write_sha256sums_for_binary(dest_dir, bin_name, src_sha)
            resolved_which = shutil.which("fractalpus-native")
            return {
                "ok": True,
                "already_on_path": False,
                "linked_path": str(dest_bin),
                "which_path": resolved_which or str(dest_bin),
                "sha256": src_sha,
            }
        except OSError:
            continue

    return {
        "ok": False,
        "already_on_path": False,
        "which_path": existing_which,
        "error": "no_writable_user_path_dir",
    }


def _collect_new_capabilities(
    repo_root: Path,
    previous_sha: str | None,
    current_sha: str,
) -> list[str]:
    """Summarize newly changed top-level subsystems/skills since previous verified SHA."""
    if not previous_sha or previous_sha == current_sha:
        return []
    proc = _run_git(
        repo_root,
        "diff",
        "--no-renames",
        "--name-only",
        previous_sha,
        current_sha,
        timeout=5.0,
    )
    if proc.returncode != 0 or not proc.stdout:
        return []
    areas: set[str] = set()
    for line in proc.stdout.splitlines():
        rel = line.strip().replace("\\", "/")
        if not rel or rel.startswith(("tests/", ".ops/", "docs/")):
            continue
        parts = rel.split("/")
        if len(parts) >= 2 and parts[0] in ("fractalpus", "skills", "hooks", "scripts", "fractalpus-native"):
            areas.add(f"{parts[0]}/{parts[1]}")
        elif parts:
            areas.add(parts[0])
    return sorted(areas)[:25]


def emit_self_upgrade_activated_event(
    repo_root: Path | str,
    *,
    version: str,
    merge_commit_sha: str,
    previous_commit_sha: str | None = None,
    native_binary_sha256: str = "",
    observed_upgrade_epoch: int | str | None = None,
    new_capabilities: Sequence[str] = (),
    elapsed_s: float = 0.0,
    within_budget: bool = True,
    bus_inbox_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Emit structured ``[SELF_UPGRADE_ACTIVATED]`` event into ``.ops/bus_inbox/``."""
    root = Path(repo_root).expanduser().resolve()
    inbox = Path(bus_inbox_dir).expanduser().resolve() if bus_inbox_dir is not None else (root / _BUS_INBOX_REL_PATH)
    short_sha = str(merge_commit_sha or "")[:8] or "unknown"
    ts_ns = time.time_ns()
    event_id = f"self_upgrade_activated_{short_sha}_{ts_ns}"
    event_path = inbox / f"{event_id}.json"
    caps = list(new_capabilities)
    if not caps and previous_commit_sha:
        caps = _collect_new_capabilities(root, previous_commit_sha, merge_commit_sha)
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "event_id": event_id,
        "event_type": "[SELF_UPGRADE_ACTIVATED]",
        "tag": "[SELF_UPGRADE_ACTIVATED]",
        "version": str(version or "").strip(),
        "merge_commit_sha": str(merge_commit_sha or "").strip(),
        "previous_commit_sha": str(previous_commit_sha or "").strip() or None,
        "native_binary_sha256": str(native_binary_sha256 or "").strip().lower() or None,
        "observed_upgrade_epoch": observed_upgrade_epoch,
        "new_capabilities": caps,
        "elapsed_s": round(float(elapsed_s), 3),
        "within_budget_180s": bool(within_budget),
        "emitted_utc": _utc_now_iso(),
        "action": "replan_and_assimilate_new_organs",
    }
    _atomic_write_bytes(event_path, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return {"event_path": str(event_path), "event_id": event_id, "payload": payload}


_WHEEL_CANONICAL_VERIFY_MEMBERS: tuple[str, ...] = (
    "fractalpus/__init__.py",
    "fractalpus/local_self_upgrade.py",
    "fractalpus/upgrade_cells/local_main_sync.py",
    "fractalpus/commands/upgrade_cmd.py",
)

_POST_INSTALL_VERIFY_SNIPPET = (
    "import hashlib, importlib.metadata, importlib.util, json, os, site, sys, sysconfig\n"
    "check_files = json.loads(sys.argv[1]) if len(sys.argv) > 1 else []\n"
    "import fractalpus\n"
    "ver = str(getattr(fractalpus, '__version__', '') or '').strip()\n"
    "if not ver:\n"
    "    try:\n"
    "        ver = str(importlib.metadata.version('fractalpus') or '').strip()\n"
    "    except Exception:\n"
    "        ver = ''\n"
    "origin = getattr(fractalpus, '__file__', None)\n"
    "if not origin:\n"
    "    spec = importlib.util.find_spec('fractalpus')\n"
    "    origin = getattr(spec, 'origin', None) if spec is not None else None\n"
    "pkg_loc = os.path.realpath(str(origin)) if origin else ''\n"
    "pkg_dir = os.path.dirname(pkg_loc) if pkg_loc else ''\n"
    "roots = []\n"
    "try:\n"
    "    roots.extend(site.getsitepackages())\n"
    "except Exception:\n"
    "    pass\n"
    "try:\n"
    "    user_site = site.getusersitepackages()\n"
    "    if user_site:\n"
    "        roots.append(user_site)\n"
    "except Exception:\n"
    "    pass\n"
    "for key in ('purelib', 'platlib'):\n"
    "    try:\n"
    "        p = sysconfig.get_path(key)\n"
    "        if p:\n"
    "            roots.append(p)\n"
    "    except Exception:\n"
    "        pass\n"
    "norm_loc = os.path.normcase(pkg_loc)\n"
    "is_site = ('site-packages' in norm_loc or 'dist-packages' in norm_loc)\n"
    "if not is_site and pkg_loc:\n"
    "    for r in roots:\n"
    "        nr = os.path.normcase(os.path.realpath(r))\n"
    "        if nr and (norm_loc == nr or norm_loc.startswith(nr + os.sep)):\n"
    "            is_site = True\n"
    "            break\n"
    "digests = {}\n"
    "for rel in check_files:\n"
    "    fpath = os.path.join(pkg_dir, *rel.split('/')) if pkg_dir else ''\n"
    "    if fpath and os.path.isfile(fpath):\n"
    "        h = hashlib.sha256()\n"
    "        with open(fpath, 'rb') as fh:\n"
    "            for chunk in iter(lambda: fh.read(65536), b''):\n"
    "                h.update(chunk)\n"
    "        digests[rel] = h.hexdigest().lower()\n"
    "    else:\n"
    "        digests[rel] = None\n"
    "print(json.dumps({'version': ver, 'package_location': pkg_loc, 'package_dir': pkg_dir, 'is_site_packages': is_site, 'digests': digests}))\n"
)


def _extract_wheel_verification_digests(whl: Path) -> dict[str, str]:
    """Return ``{rel_inside_fractalpus_pkg: sha256_hex}`` for key Python files inside ``whl``."""
    digests: dict[str, str] = {}
    try:
        with zipfile.ZipFile(whl, "r") as zf:
            names = set(zf.namelist())
            targets = [m for m in _WHEEL_CANONICAL_VERIFY_MEMBERS if m in names]
            if not targets:
                targets = sorted(
                    n
                    for n in names
                    if n.startswith("fractalpus/") and n.endswith(".py") and not n.endswith("/")
                )[:8]
            for member in targets:
                rel = member[len("fractalpus/") :]
                if not rel:
                    continue
                digests[rel] = hashlib.sha256(zf.read(member)).hexdigest().lower()
    except (OSError, zipfile.BadZipFile, KeyError):
        return {}
    return digests


def _install_single_wheel_and_verify(
    exe: str,
    whl: Path,
    tmp_cwd: str,
    clean_env: dict[str, str],
    norm_expected: str,
    timeout: float,
    *,
    expected_commit_sha: str | None = None,
    expected_wheel_sha256: str = "",
    expected_digests: dict[str, str] | None = None,
) -> dict[str, Any]:
    digests_to_check = dict(expected_digests or {})
    check_files = sorted(digests_to_check.keys())
    row: dict[str, Any] = {
        "interpreter": exe,
        "ok": False,
        "version": "",
        "is_site_packages": False,
        "package_location": "",
        "commit_sha": expected_commit_sha,
        "wheel_sha256": expected_wheel_sha256,
        "verified_files": [],
        "install_rc": None,
        "verify_rc": None,
        "error": None,
    }
    try:
        inst = subprocess.run(
            [exe, "-m", "pip", "install", "--force-reinstall", "--no-deps", str(whl)],
            cwd=tmp_cwd,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        row["install_rc"] = inst.returncode
        if inst.returncode != 0:
            err_text = (inst.stderr or inst.stdout or "").strip()[-400:]
            row["error"] = err_text
            if _is_pep668_pip_error(err_text):
                row["pep668_externally_managed"] = True
            return row

        ver_proc = subprocess.run(
            [exe, "-I", "-B", "-c", _POST_INSTALL_VERIFY_SNIPPET, json.dumps(check_files)],
            cwd=tmp_cwd,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15.0,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        row["verify_rc"] = ver_proc.returncode
        if ver_proc.returncode != 0:
            row["error"] = (ver_proc.stderr or ver_proc.stdout or "").strip()[-400:]
            return row
        raw_lines = [ln.strip() for ln in (ver_proc.stdout or "").splitlines() if ln.strip()]
        if not raw_lines:
            row["error"] = "empty post-install verification output"
            return row
        try:
            probe = json.loads(raw_lines[-1])
        except (json.JSONDecodeError, ValueError) as exc:
            row["error"] = f"invalid post-install verification JSON: {exc}"
            return row
        if not isinstance(probe, dict):
            row["error"] = "post-install verification output is not a JSON object"
            return row

        imported_ver = str(probe.get("version") or "").strip()
        pkg_loc = str(probe.get("package_location") or "").strip()
        pkg_dir = str(probe.get("package_dir") or "").strip()
        is_site_packages = bool(probe.get("is_site_packages"))
        actual_digests = probe.get("digests") if isinstance(probe.get("digests"), dict) else {}

        row["version"] = imported_ver
        row["package_location"] = pkg_loc
        row["is_site_packages"] = is_site_packages

        if not imported_ver:
            row["error"] = "empty imported fractalpus.__version__"
            return row
        if norm_expected and imported_ver.lstrip("v") != norm_expected:
            row["error"] = (
                f"imported version mismatch: got {imported_ver!r}, expected {norm_expected!r}"
            )
            return row
        if not is_site_packages:
            row["error"] = f"imported fractalpus is not from site-packages: {pkg_loc!r}"
            return row

        for rel, expected_sha in digests_to_check.items():
            actual_sha = actual_digests.get(rel)
            if actual_sha is None:
                row["error"] = f"installed site-packages missing expected wheel file: {rel}"
                return row
            if str(actual_sha).lower() != expected_sha:
                row["error"] = (
                    f"installed site-packages digest mismatch for {rel}: "
                    f"got {actual_sha}, expected {expected_sha}"
                )
                return row

        if pkg_dir and Path(pkg_dir).is_dir():
            meta_payload = {
                "schema_version": _SCHEMA_VERSION,
                "commit_sha": expected_commit_sha,
                "version": imported_ver,
                "wheel_name": whl.name,
                "wheel_sha256": expected_wheel_sha256,
                "installed_utc": _utc_now_iso(),
            }
            _atomic_write_bytes(
                Path(pkg_dir) / _WHEEL_INSTALL_META_FILENAME,
                (json.dumps(meta_payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            )

        row["verified_files"] = check_files
        row["ok"] = True
    except (OSError, subprocess.TimeoutExpired) as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"
    return row


def _default_wheel_install_timeout() -> float:
    """Resolve default wheel install timeout, honoring FRACTALPUS_WHEEL_INSTALL_TIMEOUT_SECONDS."""
    raw = os.environ.get("FRACTALPUS_WHEEL_INSTALL_TIMEOUT_SECONDS", "").strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = 0.0
        if parsed > 0.0:
            return parsed
    return 300.0 if os.name == "nt" else 120.0


def _is_timeout_install_row(row: dict[str, Any]) -> bool:
    """Return True when an interpreter wheel-install result failed due to timeout."""
    if row.get("ok"):
        return False
    err = str(row.get("error") or "")
    return "TimeoutExpired" in err or "timed out" in err.lower()


def install_wheel_across_interpreters(
    wheel_path: Path | str,
    interpreters: Sequence[str | Path],
    *,
    expected_version: str | None = None,
    expected_commit_sha: str | None = None,
    timeout: float | None = None,
) -> list[dict[str, Any]]:
    """Force-reinstall wheel across all interpreters in parallel and verify import with ``PYTHONPATH=''``."""
    whl = Path(wheel_path).expanduser().resolve()
    if not whl.is_file():
        raise FileNotFoundError(f"Wheel not found: {whl}")
    norm_expected = str(expected_version or "").strip().lstrip("v") if expected_version is not None else ""
    expected_wheel_sha256 = _sha256_file(whl)
    expected_digests = _extract_wheel_verification_digests(whl)
    exe_list = [str(raw_exe) for raw_exe in interpreters]
    if not exe_list:
        return []
    effective_timeout = _default_wheel_install_timeout() if timeout is None else float(timeout)

    clean_env = dict(os.environ)
    clean_env["PYTHONPATH"] = ""

    with tempfile.TemporaryDirectory(prefix="fractalpus-whl-verify-") as tmp_cwd:
        if len(exe_list) == 1:
            return [
                _install_single_wheel_and_verify(
                    exe_list[0],
                    whl,
                    tmp_cwd,
                    clean_env,
                    norm_expected,
                    effective_timeout,
                    expected_commit_sha=expected_commit_sha,
                    expected_wheel_sha256=expected_wheel_sha256,
                    expected_digests=expected_digests,
                )
            ]
        # Parallelize across all discovered interpreters (no static invented cap).
        with ThreadPoolExecutor(max_workers=len(exe_list)) as pool:
            futures = [
                pool.submit(
                    _install_single_wheel_and_verify,
                    exe,
                    whl,
                    tmp_cwd,
                    clean_env,
                    norm_expected,
                    effective_timeout,
                    expected_commit_sha=expected_commit_sha,
                    expected_wheel_sha256=expected_wheel_sha256,
                    expected_digests=expected_digests,
                )
                for exe in exe_list
            ]
            results = [fut.result() for fut in futures]

        for idx, row in enumerate(results):
            if _is_timeout_install_row(row):
                initial_err = str(row.get("error") or "")
                retried = _install_single_wheel_and_verify(
                    exe_list[idx],
                    whl,
                    tmp_cwd,
                    clean_env,
                    norm_expected,
                    effective_timeout,
                    expected_commit_sha=expected_commit_sha,
                    expected_wheel_sha256=expected_wheel_sha256,
                    expected_digests=expected_digests,
                )
                retried["retried_sequential_after_timeout"] = True
                retried["initial_timeout_error"] = initial_err
                results[idx] = retried

        return results


def discover_local_blood_compiler() -> Path | None:
    """Locate a local Blood compiler binary without hardcoded usernames."""
    for env_key in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            cand = Path(raw).expanduser()
            if cand.is_file():
                return cand.resolve()

    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            cand = Path(local_app) / "Programs" / "Blood" / "bin" / "blood.exe"
            if cand.is_file():
                return cand.resolve()

    which_blood = shutil.which("blood")
    if which_blood:
        cand = Path(which_blood)
        if cand.is_file():
            return cand.resolve()

    home_name = "blood.exe" if os.name == "nt" else "blood"
    home_cand = Path.home() / ".blood" / "bin" / home_name
    if home_cand.is_file():
        return home_cand.resolve()

    return None


def _native_source_changed_since_last_receipt(repo_root: Path) -> bool:
    last_sha = _read_last_receipt_sha(repo_root, require_native_rebuilt=True)
    if not last_sha:
        return True
    diff_proc = _run_git(repo_root, "diff", "--name-only", last_sha, "HEAD", "--", "fractalpus-native")
    if diff_proc.returncode != 0:
        return True
    return bool(diff_proc.stdout.strip())


def _default_shared_blood_db() -> Path:
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) if local_app else Path.home() / "AppData" / "Local"
        return base / "fractalpus" / "cache" / _DEFAULT_SHARED_DB_NAME
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg_cache) if xdg_cache else Path.home() / ".cache"
    return base / "fractalpus" / _DEFAULT_SHARED_DB_NAME


def _upsert_sha256sums_file(sums_path: Path, binary_name: str, digest_hex: str) -> Path:
    """Atomically upsert ``binary_name`` in ``sums_path``, preserving other entries."""
    digest_norm = digest_hex.strip().lower()
    entries: dict[str, str] = {}
    if sums_path.is_file():
        try:
            for line in sums_path.read_text(encoding="utf-8-sig").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                parts = stripped.split(None, 1)
                if len(parts) == 2 and _HEX64_RE.match(parts[0]):
                    entries[parts[1].lstrip("*").strip()] = parts[0].lower()
        except (OSError, UnicodeDecodeError):
            entries = {}
    entries[binary_name] = digest_norm
    content = "".join(f"{entries[name]}  {name}\n" for name in sorted(entries))
    _atomic_write_bytes(sums_path, content.encode("utf-8"))
    return sums_path


def _write_sha256sums_for_binary(dir_path: Path, binary_name: str, digest_hex: str) -> Path:
    sums_path = _upsert_sha256sums_file(dir_path / "SHA256SUMS.txt", binary_name, digest_hex)
    prefixed_path = dir_path / "fractalpus-native-SHA256SUMS.txt"
    if prefixed_path.is_file():
        _upsert_sha256sums_file(prefixed_path, binary_name, digest_hex)
    return sums_path


def _stage_binary_and_manifest_atomic(
    src_bin: Path,
    dest_dir: Path,
    binary_name: str,
    digest_hex: str,
) -> Path:
    """Atomically copy binary, verify its on-disk SHA-256, then sync SHA256SUMS manifests."""
    expected = digest_hex.strip().lower()
    dest_bin = dest_dir / binary_name
    _atomic_copy_file(src_bin, dest_bin, make_executable=True)
    actual = _sha256_file(dest_bin)
    if actual != expected:
        raise RuntimeError(
            f"Staged binary SHA-256 mismatch for {dest_bin}: expected {expected}, got {actual}"
        )
    _write_sha256sums_for_binary(dest_dir, binary_name, expected)
    return dest_bin


def sync_native_binaries_and_sums_atomic(
    src_dir: Path | str,
    target_dirs: Sequence[Path | str],
    *,
    binary_names: Sequence[str] = ("fractalpus-native.exe", "fractalpus-nativew.exe"),
) -> dict[str, Any]:
    """Atomically sync native binaries and matching SHA256SUMS.txt across all target directories."""
    src_root = Path(src_dir).expanduser().resolve()
    present_bins: list[tuple[str, Path, str]] = []
    for name in binary_names:
        cand = src_root / name
        if cand.is_file():
            present_bins.append((name, cand, _sha256_file(cand)))

    if not present_bins:
        return {"ok": False, "error": f"no_native_binaries_in:{src_root}", "synced_dirs": [], "errors": []}

    synced_dirs: list[str] = []
    installed_paths: list[str] = []
    sums_paths: list[str] = []
    errors: list[str] = []

    seen: set[str] = set()
    for raw_dir in target_dirs:
        dest_dir = Path(raw_dir).expanduser().resolve()
        key = os.path.normcase(os.path.abspath(str(dest_dir)))
        if key in seen:
            continue
        seen.add(key)
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            for name, src_bin, digest in present_bins:
                staged = _stage_binary_and_manifest_atomic(src_bin, dest_dir, name, digest)
                installed_paths.append(str(staged))
            sums_paths.append(str(dest_dir / "SHA256SUMS.txt"))
            synced_dirs.append(str(dest_dir))
        except (OSError, RuntimeError) as exc:
            errors.append(f"{dest_dir}: {type(exc).__name__}: {exc}")

    return {
        "ok": len(errors) == 0 and bool(synced_dirs),
        "binaries": {name: digest for name, _, digest in present_bins},
        "synced_dirs": synced_dirs,
        "installed_paths": installed_paths,
        "sums_paths": sums_paths,
        "errors": errors,
    }


def build_and_stage_native_blood(
    repo_root: Path | str,
    *,
    stage_dirs: Sequence[Path | str] | None = None,
    blood_bin: str | Path | None = None,
    force_rebuild: bool = False,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Build unified ``fractalpus-native`` from ``fractalpus-native/cli``, self-test, and stage atomically."""
    root = Path(repo_root).expanduser().resolve()
    cli_dir = root / "fractalpus-native" / "cli"
    bin_name = _native_binary_name()
    target_dirs = [Path(d).expanduser().resolve() for d in stage_dirs] if stage_dirs is not None else _default_native_stage_dirs(root)
    primary_bin = target_dirs[0] / bin_name if target_dirs else (root / ".ops" / "native" / bin_name)

    should_build = force_rebuild or (not primary_bin.is_file()) or _native_source_changed_since_last_receipt(root)
    if not should_build:
        existing_sha = _sha256_file(primary_bin) if primary_bin.is_file() else None
        return {
            "ok": True,
            "rebuilt": False,
            "skipped_reason": "unchanged_since_last_receipt",
            "binary_path": str(primary_bin),
            "sha256": existing_sha,
            "staged_paths": [str(primary_bin)],
        }

    if not cli_dir.is_dir():
        return {
            "ok": False,
            "rebuilt": False,
            "error": f"Native CLI source directory not found: {cli_dir}",
            "binary_path": None,
            "sha256": None,
            "staged_paths": [],
        }

    compiler = Path(blood_bin).expanduser().resolve() if blood_bin is not None else discover_local_blood_compiler()
    if compiler is None or not compiler.is_file():
        return {
            "ok": False,
            "rebuilt": False,
            "error": "Local Blood compiler not found (checked BLOOD_BIN, FRACTALPUS_BLOOD_BIN, LOCALAPPDATA, PATH, ~/.blood/bin).",
            "binary_path": None,
            "sha256": None,
            "staged_paths": [],
        }

    shared_db = _default_shared_blood_db()
    shared_db.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="fractalpus-native-build-") as tmp_dir:
        tmp_out = Path(tmp_dir) / bin_name
        build_proc = subprocess.run(
            [str(compiler), "build", "--release", "-o", str(tmp_out), "--db", str(shared_db)],
            cwd=str(cli_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            creationflags=_NO_WINDOW_FLAGS,
            check=False,
        )
        if build_proc.returncode != 0 or not tmp_out.is_file():
            detail = (build_proc.stderr or build_proc.stdout or "").strip()[-800:]
            return {
                "ok": False,
                "rebuilt": False,
                "error": f"blood build failed (rc={build_proc.returncode}): {detail}",
                "binary_path": None,
                "sha256": None,
                "staged_paths": [],
            }

        selftest_proc = subprocess.run(
            [str(tmp_out), "self-test", "--json"],
            cwd=tmp_dir,
            capture_output=True,
            text=True,
            timeout=15.0,
            shell=False,
            creationflags=_NO_WINDOW_FLAGS,
            check=False,
        )
        if selftest_proc.returncode != 0:
            detail = (selftest_proc.stderr or selftest_proc.stdout or "").strip()[-400:]
            return {
                "ok": False,
                "rebuilt": False,
                "error": f"fractalpus-native self-test failed (rc={selftest_proc.returncode}): {detail}",
                "binary_path": None,
                "sha256": None,
                "staged_paths": [],
            }
        try:
            st_payload = json.loads(selftest_proc.stdout.strip())
        except (json.JSONDecodeError, ValueError) as exc:
            return {
                "ok": False,
                "rebuilt": False,
                "error": f"fractalpus-native self-test emitted invalid JSON: {exc}",
                "binary_path": None,
                "sha256": None,
                "staged_paths": [],
            }
        if not isinstance(st_payload, dict) or st_payload.get("ok") is not True:
            return {
                "ok": False,
                "rebuilt": False,
                "error": f"fractalpus-native self-test returned ok!=true: {st_payload!r}",
                "binary_path": None,
                "sha256": None,
                "staged_paths": [],
            }

        digest_hex = _sha256_file(tmp_out)
        staged_paths: list[str] = []
        for sdir in target_dirs:
            dest_bin = _stage_binary_and_manifest_atomic(tmp_out, sdir, bin_name, digest_hex)
            staged_paths.append(str(dest_bin))

    return {
        "ok": True,
        "rebuilt": True,
        "binary_path": staged_paths[0] if staged_paths else None,
        "sha256": digest_hex,
        "staged_paths": staged_paths,
        "compiler": str(compiler),
    }


def _probe_dispatcher_case(
    name: str,
    expected: str,
    argv: list[str],
    payload: dict[str, Any],
    workspace: str,
    env: dict[str, str],
    *,
    expect_native: bool = False,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "name": name,
        "ok": False,
        "blocked": False,
        "native_fallback_detected": False,
    }
    try:
        proc = subprocess.run(
            argv,
            cwd=workspace,
            env=env,
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            timeout=15.0,
            shell=False,
            creationflags=_NO_WINDOW_FLAGS,
            check=False,
        )
        row["exit_code"] = proc.returncode
        stderr_lower = (proc.stderr or b"").decode("utf-8", errors="replace").lower()
        fallback_detected = any(tok in stderr_lower for tok in _NATIVE_FALLBACK_STDERR_TOKENS)
        row["native_fallback_detected"] = fallback_detected
        if proc.returncode != 0:
            return row
        resp = json.loads(proc.stdout.decode("utf-8-sig"))
        if not isinstance(resp, dict):
            return row
        nested = resp.get("hookSpecificOutput") or {}
        if not isinstance(nested, dict):
            return row
        decisions = {
            str(obj.get(key, "")).strip().lower()
            for obj in (resp, nested)
            for key in ("decision", "permissionDecision")
        }
        blocked = bool(decisions & {"deny", "block"})
        row["blocked"] = blocked
        verdict_ok = blocked if expected == "deny" else ("allow" in decisions and not blocked)
        if expect_native and fallback_detected:
            row["ok"] = False
            row["error"] = "native_fallback_detected"
        else:
            row["ok"] = verdict_ok
    except (OSError, ValueError, UnicodeDecodeError, subprocess.TimeoutExpired) as exc:
        row["error"] = type(exc).__name__
    return row


def run_native_deny_parity_canary(
    plugin_root: Path | str,
    *,
    python_exe: str | None = None,
    native_bin: str | Path | None = None,
    native_sha256: str | None = None,
) -> dict[str, Any]:
    """Run PreToolUse deny-parity canary with native hooks ENABLED under ``-I -S -B``."""
    root = Path(plugin_root).resolve()
    dispatcher = root / "hooks" / "pre_tool_use_dispatcher.py"
    if not dispatcher.is_file():
        return {"ok": False, "probes": [], "error": f"missing dispatcher: {dispatcher}"}

    expect_native = native_bin is not None
    argv = [str(python_exe or sys.executable), "-I", "-S", "-B", str(dispatcher)]
    cases = [
        ("benign_command", "allow", "run_command", {"CommandLine": "echo hello"}),
        ("secret_command", "deny", "run_command", {"CommandLine": "echo ghp_" + "x" * 36}),
        ("forbidden_write", "deny", "write_file", {"file_path": ".env", "content": "NAME=value"}),
        ("forbidden_read", "deny", "read_file", {"Path": ".env"}),
    ]
    probes: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="fractalpus-native-canary-") as workspace:
        ws_path = Path(workspace)
        (ws_path / ".git").mkdir()
        (ws_path / "fractalpus.config.json").write_text(
            json.dumps({"safety_rails": {"forbidden_path_patterns": [r"\.env$"]}}) + "\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env.pop("FRACTALPUS_DISABLE_NATIVE_HOOKS", None)
        env.pop("FRACTALPUS_DISABLE_NATIVE_BLOOD", None)
        env.update(
            {
                "PYTHONPATH": "",
                "PYTHONNOUSERSITE": "1",
                "HOME": workspace,
                "USERPROFILE": workspace,
                "PLUGIN_ROOT": str(root),
                "FRACTALPUS_ROOT": str(root),
                "FRACTALPUS_NO_AUTO_PLUGIN_SYNC": "1",
                "FRACTALPUS_OPS_DIR": str(ws_path / ".ops"),
                "FRACTALPUS_USER_CONFIG": str(ws_path / "config.json"),
            }
        )
        if native_bin is not None:
            env["FRACTALPUS_NATIVE_HOOK_BIN"] = str(native_bin)
        if native_sha256 is not None:
            env["FRACTALPUS_NATIVE_HOOK_SHA256"] = str(native_sha256).strip()

        for name, expected, tool, args in cases:
            case_args = dict(args)
            if name == "forbidden_read":
                case_args["Path"] = str(ws_path / ".env")
            payload: dict[str, Any] = {
                "cwd": workspace,
                "workspacePaths": [workspace],
                "level": "L3",
                "toolCall": {"name": tool, "args": case_args},
            }
            probes.append(
                _probe_dispatcher_case(
                    name,
                    expected,
                    argv,
                    payload,
                    workspace,
                    env,
                    expect_native=expect_native,
                )
            )

    native_fallback = any(bool(p.get("native_fallback_detected")) for p in probes)
    return {
        "ok": all(p["ok"] for p in probes),
        "native_bin_requested": expect_native,
        "native_fallback_detected": native_fallback,
        "native_bin": str(native_bin) if native_bin is not None else None,
        "probes": probes,
    }


def _quote_hook_python_exe(python_exe: str) -> str:
    """Return a shell-safe quoted absolute Python executable path for hooks.json."""
    exe = str(python_exe or "").strip()
    if len(exe) >= 2 and exe[0] == exe[-1] and exe[0] in ('"', "'"):
        exe = exe[1:-1].strip()
    if not exe:
        raise ValueError("python_exe must be non-empty")
    is_win_path = (
        os.name == "nt"
        or bool(re.match(r"^[A-Za-z]:[\\/]", exe))
        or ("\\" in exe and not exe.startswith("/"))
    )
    if is_win_path:
        return f'"{exe}"'
    if any(ch in exe for ch in ('"', "$", "`", "\\")):
        return shlex.quote(exe)
    return f'"{exe}"'


def _rewrite_hook_command_python(command: str, quoted_exe: str) -> tuple[str, bool]:
    """Rewrite a bare leading ``python`` / ``python3`` token to ``quoted_exe``."""
    match = _BARE_LEADING_PYTHON_RE.match(command)
    if not match:
        return command, False
    prefix = match.group(1)
    rest = command[match.end():]
    return f"{prefix}{quoted_exe}{rest}", True


def stamp_installed_hooks_json_python(
    hooks_json_path: Path | str,
    python_exe: str | None = None,
) -> dict[str, Any]:
    """Stamp bare leading ``python`` / ``python3`` tokens in an **installed** ``hooks.json``.

    Idempotent: already-stamped quoted or absolute paths are left untouched so
    re-running never double-quotes or corrupts paths containing spaces.
    """
    path = Path(hooks_json_path)
    raw_exe = str(python_exe if python_exe is not None else sys.executable).strip()
    if len(raw_exe) >= 2 and raw_exe[0] == raw_exe[-1] and raw_exe[0] in ('"', "'"):
        raw_exe = raw_exe[1:-1].strip()
    if not raw_exe:
        return {
            "ok": False,
            "path": str(path),
            "python_exe": "",
            "changed": False,
            "stamped_count": 0,
            "error": "python_exe_empty",
        }
    if (
        not os.path.isabs(raw_exe)
        and not raw_exe.startswith("/")
        and not re.match(r"^[A-Za-z]:[\\/]", raw_exe)
    ):
        raw_exe = os.path.abspath(raw_exe)
    if not path.is_file():
        return {
            "ok": False,
            "path": str(path),
            "python_exe": raw_exe,
            "changed": False,
            "stamped_count": 0,
            "error": "hooks_json_missing",
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError) as exc:
        return {
            "ok": False,
            "path": str(path),
            "python_exe": raw_exe,
            "changed": False,
            "stamped_count": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }
    if not isinstance(data, dict):
        return {
            "ok": False,
            "path": str(path),
            "python_exe": raw_exe,
            "changed": False,
            "stamped_count": 0,
            "error": "hooks_json_not_object",
        }

    quoted_exe = _quote_hook_python_exe(raw_exe)
    stamped_count = 0
    command_count = 0

    def _stamp_hook_item(item: Any) -> None:
        nonlocal stamped_count, command_count
        if not isinstance(item, dict):
            return
        cmd = item.get("command")
        if isinstance(cmd, str):
            if cmd.strip():
                command_count += 1
            new_cmd, changed = _rewrite_hook_command_python(cmd, quoted_exe)
            if changed:
                item["command"] = new_cmd
                stamped_count += 1
        nested = item.get("hooks")
        if isinstance(nested, list):
            for sub in nested:
                _stamp_hook_item(sub)

    for entry in data.values():
        if not isinstance(entry, dict):
            continue
        for value in entry.values():
            if not isinstance(value, list):
                continue
            for item in value:
                _stamp_hook_item(item)

    if command_count == 0:
        return {
            "ok": False,
            "path": str(path),
            "python_exe": raw_exe,
            "changed": False,
            "stamped_count": 0,
            "error": "hooks_json_empty_or_no_commands",
        }

    if stamped_count > 0:
        encoded = (json.dumps(data, indent=2) + "\n").encode("utf-8")
        _atomic_write_bytes(path, encoded)

    return {
        "ok": True,
        "path": str(path),
        "python_exe": raw_exe,
        "quoted_python_exe": quoted_exe,
        "changed": stamped_count > 0,
        "stamped_count": stamped_count,
        "command_count": command_count,
    }


def _copy_plugin_tree(
    source_root: Path,
    staged_dir: Path,
    *,
    commit_sha: str,
    version: str,
    python_exe: str | None = None,
    create_dir: bool = True,
) -> None:
    """Copy ONLY canonical plugin whitelist entries into ``staged_dir``.

    Never calls ``source_root.iterdir()`` so malformed untracked repo debris
    (temp test dirs with spaces, Unicode PUA colons, etc.) cannot trigger
    ``[WinError 3]`` during plugin staging.
    """
    if create_dir:
        staged_dir.mkdir(parents=True, exist_ok=False)

    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        for name in names:
            if name in _PLUGIN_COPY_EXCLUDES or _is_malformed_entry_name(name):
                ignored.add(name)
                continue
            if Path(name).suffix.lower() in _PLUGIN_COPY_EXCLUDE_SUFFIXES:
                ignored.add(name)
        return ignored

    for dir_name in sorted(_PLUGIN_COPY_WHITELIST_DIRS):
        entry = source_root / dir_name
        if not entry.is_dir() or is_link(entry):
            continue
        shutil.copytree(
            entry,
            staged_dir / dir_name,
            ignore=_ignore,
            symlinks=False,
            copy_function=_copy_file_durable,
        )

    for file_name in sorted(_PLUGIN_COPY_WHITELIST_FILES):
        entry = source_root / file_name
        if not entry.is_file() or is_link(entry):
            continue
        _copy_file_durable(entry, staged_dir / file_name)

    for rel_doc in _PLUGIN_COPY_CORE_DOCS:
        entry = source_root / rel_doc
        if not entry.is_file() or is_link(entry):
            continue
        dest_doc = staged_dir / rel_doc
        dest_doc.parent.mkdir(parents=True, exist_ok=True)
        _copy_file_durable(entry, dest_doc)

    staged_hooks_json = staged_dir / "hooks.json"
    if not staged_hooks_json.is_file():
        raise RuntimeError(
            f"Staged plugin is missing required hooks.json: {staged_hooks_json}"
        )
    stamp_res = stamp_installed_hooks_json_python(
        staged_hooks_json,
        python_exe=python_exe or sys.executable,
    )
    if not stamp_res.get("ok"):
        raise RuntimeError(
            f"Failed to stamp absolute Python in staged hooks.json: {stamp_res.get('error')}"
        )
    try:
        from fractalpus.native_cutover.hooks_rewriter import (
            maybe_auto_cutover_hooks_json,
        )

        maybe_auto_cutover_hooks_json(
            staged_hooks_json,
            expected_version=version,
            python_exe=python_exe or sys.executable,
        )
    except (ImportError, OSError, ValueError, RuntimeError):
        pass

    marker_payload = {
        "managed": True,
        "install_mode": "copy",
        "source_repo": str(source_root),
        "commit_sha": commit_sha,
        "version": version,
        "installed_utc": _utc_now_iso(),
    }
    _atomic_write_bytes(
        staged_dir / _INSTALL_MARKER_FILE,
        (json.dumps(marker_payload, indent=2) + "\n").encode("utf-8"),
    )


def _format_stripped_path_canary_failures(verify_info: dict[str, Any]) -> list[str]:
    """Return compact failed stripped-path hook entry names/errors for diagnostics."""
    stripped_res = verify_info.get("stripped_path_canary")
    if not isinstance(stripped_res, dict):
        return []
    failures: list[str] = []
    top_err = stripped_res.get("error")
    if top_err:
        failures.append(str(top_err))
    for row in stripped_res.get("results", []):
        if isinstance(row, dict) and not row.get("ok"):
            entry = str(row.get("entry") or row.get("event") or "hook")
            err = str(row.get("error") or f"exit_code={row.get('exit_code')}")
            failures.append(f"{entry}: {err}")
    return failures[:6]


def _format_stripped_path_failure_note(verify_info: dict[str, Any]) -> str:
    """Return a diagnostic suffix describing stripped-path canary failure classification."""
    if verify_info.get("stripped_path_canary_ok", True):
        return ""
    kind = str(verify_info.get("stripped_path_failure_kind") or "genuine_breakage")
    if (
        kind == "transient_cpu_load_timeout"
        and verify_info.get("canary_5of5_ok")
        and verify_info.get("native_deny_parity_ok")
    ):
        return (
            ", stripped_path_failure_kind=transient_cpu_load_timeout "
            "(canary 5/5 and native deny parity passed; retry upgrade when CPU load settles)"
        )
    return f", stripped_path_failure_kind={kind}"


def _verify_plugin_slot(
    plugin_root: Path,
    interpreters: Sequence[str],
    *,
    native_bin: str | Path | None = None,
    native_sha256: str | None = None,
) -> dict[str, Any]:
    """Run NUL-byte canary, pure-stdlib AST audit, isolated 5/5 canary (all interpreters), and native deny-parity canary."""
    nul_corrupted_files = _tree_has_nul_text_files(plugin_root)
    nul_clean_ok = not nul_corrupted_files
    violations = audit_hooks_pure_stdlib(plugin_root / "hooks")
    def _run_iso_canary(exe: str) -> dict[str, Any]:
        res = run_hook_isolation_canary(plugin_root, python_exe=exe, isolated=True)
        res["interpreter"] = exe
        return res

    iso_results: list[dict[str, Any]] = []
    if len(interpreters) <= 1:
        iso_results = [_run_iso_canary(exe) for exe in interpreters]
    else:
        with ThreadPoolExecutor(max_workers=len(interpreters)) as pool:
            iso_results = list(pool.map(_run_iso_canary, interpreters))
    canary_5of5_ok = (not violations) and bool(iso_results) and all(r.get("ok") is True for r in iso_results)

    native_res = run_native_deny_parity_canary(
        plugin_root,
        python_exe=interpreters[0] if interpreters else sys.executable,
        native_bin=native_bin,
        native_sha256=native_sha256,
    )
    native_ok = native_res.get("ok") is True

    from fractalpus.hook_isolation_canary import run_stripped_path_hook_canary

    stripped_res = run_stripped_path_hook_canary(plugin_root, min_timeout=20.0, timeout_retries=2)
    stripped_ok = stripped_res.get("ok") is True
    stripped_failure_kind = str(
        stripped_res.get("failure_classification") or ("ok" if stripped_ok else "genuine_breakage")
    )
    return {
        "ok": nul_clean_ok and canary_5of5_ok and native_ok and stripped_ok,
        "nul_clean_ok": nul_clean_ok,
        "nul_corrupted_files": nul_corrupted_files,
        "violations": violations,
        "canary_5of5_ok": canary_5of5_ok,
        "isolation_results": iso_results,
        "native_deny_parity_ok": native_ok,
        "native_canary": native_res,
        "stripped_path_canary_ok": stripped_ok,
        "stripped_path_failure_kind": stripped_failure_kind,
        "stripped_path_canary": stripped_res,
    }


def _default_list_mcp_processes() -> list[dict[str, Any]]:
    """Enumerate running ``fractalpus mcp serve`` processes via OS tooling."""
    procs: list[dict[str, Any]] = []
    if os.name == "nt":
        ps_script = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -match 'fractalpus' -and $_.CommandLine -match 'mcp' -and $_.CommandLine -match 'serve' } | "
            "Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                build_powershell_command(ps_script, executable="powershell"),
                capture_output=True,
                text=True,
                timeout=5.0,
                shell=False,
                creationflags=_NO_WINDOW_FLAGS,
                check=False,
            )
            raw = proc.stdout.strip()
            if proc.returncode == 0 and raw:
                parsed = json.loads(raw)
                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    pid = item.get("ProcessId")
                    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                        procs.append(
                            {
                                "pid": pid,
                                "ppid": item.get("ParentProcessId"),
                                "cmdline": str(item.get("CommandLine") or ""),
                            }
                        )
        except (OSError, json.JSONDecodeError, ValueError, subprocess.TimeoutExpired):
            return []
        return procs

    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,args="],
            capture_output=True,
            text=True,
            timeout=5.0,
            shell=False,
            creationflags=_NO_WINDOW_FLAGS,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            for line in proc.stdout.splitlines():
                parts = line.strip().split(None, 2)
                if len(parts) < 3:
                    continue
                try:
                    pid = int(parts[0])
                    ppid = int(parts[1])
                except ValueError:
                    continue
                cmdline = parts[2]
                if _is_exact_mcp_serve_cmdline(cmdline):
                    procs.append({"pid": pid, "ppid": ppid, "cmdline": cmdline})
    except (OSError, subprocess.TimeoutExpired):
        return []
    return procs


def _default_kill_pid(pid: int) -> bool:
    """Terminate an exact numeric PID (never by process name / ``taskkill /IM``)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if pid in (os.getpid(), os.getppid()):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        if os.name == "nt":
            try:
                proc = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/F"],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    shell=False,
                    creationflags=_NO_WINDOW_FLAGS,
                    check=False,
                )
                return proc.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                return False
        return False


def _extract_version_from_proc(entry: dict[str, Any]) -> str:
    declared: list[str] = []
    raw_ver = entry.get("version")
    if isinstance(raw_ver, str) and raw_ver.strip():
        declared.append(raw_ver.strip())
    tokens = _split_cmdline_tokens(str(entry.get("cmdline") or ""))
    for idx, tok in enumerate(tokens):
        if tok == "--version":
            if idx + 1 < len(tokens) and tokens[idx + 1].strip():
                declared.append(tokens[idx + 1].strip())
        elif tok.startswith("--version="):
            val = tok.split("=", 1)[1].strip()
            if val:
                declared.append(val)
    if not declared:
        return ""
    if len(set(declared)) != 1:
        return ""
    return declared[0]


def recycle_stale_mcp_processes(
    target_version: str,
    *,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Terminate ONLY proven-older ``fractalpus mcp serve`` processes by exact numeric PID."""
    norm_target = str(target_version or "").strip()
    lister = process_lister if process_lister is not None else _default_list_mcp_processes
    killer = process_killer if process_killer is not None else _default_kill_pid
    self_pid = os.getpid()
    parent_pid = os.getppid()

    entries = lister() or []
    recycled_pids: list[int] = []
    kept_pids: list[int] = []
    errors: list[str] = []

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            continue
        cmdline = str(entry.get("cmdline") or "")
        if not _is_exact_mcp_serve_cmdline(cmdline):
            continue
        if pid in (self_pid, parent_pid):
            kept_pids.append(pid)
            continue

        proc_ver = _extract_version_from_proc(entry)
        if not _is_proven_older_version(proc_ver, norm_target):
            kept_pids.append(pid)
            continue

        try:
            if killer(pid):
                recycled_pids.append(pid)
            else:
                errors.append(f"failed_to_terminate_pid:{pid}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"pid:{pid}:{type(exc).__name__}:{exc}")

    return {
        "target_version": norm_target,
        "inspected_count": len(entries),
        "recycled_pids": recycled_pids,
        "kept_pids": kept_pids,
        "errors": errors,
    }


def _rmtree_safe(path: Path) -> None:
    if path.exists() and not is_link(path):
        shutil.rmtree(path, ignore_errors=True)


def _is_dir_lock_error(exc: BaseException) -> bool:
    """Return True for Windows sharing violations (WinError 32/5) or PermissionError on dir rename."""
    if isinstance(exc, PermissionError):
        return True
    return isinstance(exc, OSError) and getattr(exc, "winerror", None) in (5, 32)


def _ignore_top_level_runtime_dirs(root: Path) -> Callable[[str, list[str]], list[str]]:
    """Return a ``shutil.copytree`` ignore callback skipping top-level runtime state dirs."""
    resolved_root = root.resolve()

    def _ignore(dirpath: str, names: list[str]) -> list[str]:
        if Path(dirpath).resolve() == resolved_root:
            return [name for name in names if name in RUNTIME_STATE_DIRS]
        return []

    return _ignore


def _sync_tree_in_place(src_dir: Path, dst_dir: Path) -> None:
    """Atomically overwrite files from ``src_dir`` into ``dst_dir`` and prune removed entries.

    Top-level runtime state directories (``RUNTIME_STATE_DIRS``, e.g. ``.ops``) are
    explicitly skipped in both copy and prune passes so live runtime state such as
    ``live_plugin/.ops/intel_cache/intel_cache.sqlite`` is never overwritten or deleted.
    Excluded build/VCS/cache directories (``PLUGIN_COPY_EXCLUDED_DIRS``) are skipped at
    all levels during copy and best-effort pruned at top-level if previously leaked.
    """
    dst_dir.mkdir(parents=True, exist_ok=True)
    src_files: set[Path] = set()
    src_dirs: set[Path] = set()
    excluded_dirs = PLUGIN_COPY_EXCLUDED_DIRS | RUNTIME_STATE_DIRS
    prunable_excluded_dirs = PLUGIN_COPY_EXCLUDED_DIRS - RUNTIME_STATE_DIRS

    for dirpath, dirnames, filenames in os.walk(src_dir, topdown=True, followlinks=False):
        rel_dir = Path(dirpath).relative_to(src_dir)
        dirnames[:] = [d for d in dirnames if d not in excluded_dirs and not d.startswith("~")]
        if rel_dir != Path("."):
            src_dirs.add(rel_dir)
            target_dir = dst_dir / rel_dir
            if target_dir.exists() and (is_link(target_dir) or not target_dir.is_dir()):
                target_dir.unlink()
            target_dir.mkdir(parents=True, exist_ok=True)
        for dname in dirnames:
            sub_rel = rel_dir / dname if rel_dir != Path(".") else Path(dname)
            src_dirs.add(sub_rel)
            target_sub = dst_dir / sub_rel
            if target_sub.exists() and (is_link(target_sub) or not target_sub.is_dir()):
                target_sub.unlink()
            target_sub.mkdir(parents=True, exist_ok=True)
        for fname in filenames:
            if fname.startswith("~"):
                continue
            file_rel = rel_dir / fname if rel_dir != Path(".") else Path(fname)
            src_files.add(file_rel)
            src_file = src_dir / file_rel
            dst_file = dst_dir / file_rel
            if dst_file.exists() and dst_file.is_dir() and not is_link(dst_file):
                shutil.rmtree(dst_file)
            elif is_link(dst_file):
                dst_file.unlink()
            _atomic_copy_file(src_file, dst_file)

    for leaked_name in prunable_excluded_dirs:
        leaked_path = dst_dir / leaked_name
        try:
            if is_link(leaked_path) or leaked_path.is_file():
                leaked_path.unlink()
            elif leaked_path.is_dir():
                shutil.rmtree(leaked_path, ignore_errors=True)
        except OSError:
            pass

    stale_dirs: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(dst_dir, topdown=True, followlinks=False):
        rel_dir = Path(dirpath).relative_to(dst_dir)
        dirnames[:] = [
            d
            for d in dirnames
            if d not in excluded_dirs
            and not (rel_dir.parts == (".ops",) and d == "worktrees")
        ]
        for fname in filenames:
            file_rel = rel_dir / fname if rel_dir != Path(".") else Path(fname)
            if file_rel not in src_files:
                try:
                    (dst_dir / file_rel).unlink()
                except OSError:
                    pass
        for dname in dirnames:
            sub_rel = rel_dir / dname if rel_dir != Path(".") else Path(dname)
            if sub_rel not in src_dirs:
                stale_dirs.append(sub_rel)

    for sub_rel in sorted(stale_dirs, key=lambda p: len(p.parts), reverse=True):
        sub_path = dst_dir / sub_rel
        if is_link(sub_path):
            try:
                sub_path.unlink()
            except OSError:
                pass
        else:
            try:
                sub_path.rmdir()
            except OSError:
                pass


def _snapshot_dir_to_backup(live: Path, backup: Path) -> None:
    """Copy ``live`` into ``backup`` atomically, falling back to in-place sync if ``backup`` is locked."""
    state_dir = plugin_state_dir(live.parent)
    state_dir.mkdir(parents=True, exist_ok=True)
    backup.parent.mkdir(parents=True, exist_ok=True)
    tmp_backup = state_dir / f"{live.name}.backup-tmp.{os.urandom(4).hex()}"
    retired: Path | None = None
    try:
        shutil.copytree(
            live,
            tmp_backup,
            symlinks=False,
            ignore=_ignore_top_level_runtime_dirs(live),
            copy_function=_copy_file_durable,
        )
        if backup.exists():
            retired = state_dir / f"{live.name}.backup-{time.time_ns()}"
            try:
                backup.rename(retired)
                tmp_backup.rename(backup)
            except OSError as exc:
                if not _is_dir_lock_error(exc):
                    if retired.exists() and not backup.exists():
                        retired.rename(backup)
                    raise
                if retired.exists() and not backup.exists():
                    retired.rename(backup)
                retired = None
                _sync_tree_in_place(tmp_backup, backup)
        else:
            tmp_backup.rename(backup)
    finally:
        if tmp_backup.exists():
            _rmtree_safe(tmp_backup)
        if retired is not None and retired.exists():
            _rmtree_safe(retired)


_REENTRANT_LOCK_DEPTHS: dict[str, int] = {}


def _is_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` appears to be a live OS process."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            process_query_limited = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(process_query_limited, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                still_active = 259
                return bool(ok and exit_code.value == still_active)
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except (OSError, AttributeError, ValueError):
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _process_birth_time(pid: int) -> float | None:
    """Return process creation timestamp in epoch seconds, or ``None`` if unavailable."""
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            process_query_limited = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(process_query_limited, False, int(pid))
            if not handle:
                return None
            try:
                creation = wintypes.FILETIME()
                exit_t = wintypes.FILETIME()
                kernel_t = wintypes.FILETIME()
                user_t = wintypes.FILETIME()
                ok = ctypes.windll.kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(creation),
                    ctypes.byref(exit_t),
                    ctypes.byref(kernel_t),
                    ctypes.byref(user_t),
                )
                if not ok:
                    return None
                raw_100ns = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
                # Convert Windows FILETIME (1601-01-01) to Unix epoch seconds.
                return (raw_100ns / 10_000_000.0) - 11_644_473_600.0
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except (OSError, AttributeError, ValueError):
            return None
    try:
        stat_path = Path(f"/proc/{int(pid)}/stat")
        if stat_path.is_file():
            content = stat_path.read_text(encoding="utf-8", errors="ignore")
            rparen = content.rfind(")")
            if rparen != -1:
                fields = content[rparen + 2 :].split()
                if len(fields) > 19:
                    return float(fields[19])
    except OSError:
        pass
    return None


def _read_lock_holder(lock_meta_path: Path) -> dict[str, Any] | None:
    if not lock_meta_path.is_file():
        return None
    try:
        data = json.loads(lock_meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _is_lock_holder_stale(holder: dict[str, Any] | None) -> bool:
    if not isinstance(holder, dict):
        return True
    raw_pid = holder.get("pid")
    if not isinstance(raw_pid, int) or isinstance(raw_pid, bool) or raw_pid <= 0:
        return True
    if not _is_pid_alive(raw_pid):
        return True
    recorded_birth = holder.get("birth_time")
    if isinstance(recorded_birth, (int, float)):
        current_birth = _process_birth_time(raw_pid)
        if current_birth is not None and abs(current_birth - float(recorded_birth)) > 1.0:
            return True
    return False


_SINGLE_FLIGHT_THREAD_LOCK = threading.Lock()
_SINGLE_FLIGHT_IN_FLIGHT: dict[str, dict[str, Any]] = {}


def _normalize_lock_key(lock_path: Path) -> str:
    return os.path.normcase(str(lock_path.resolve()))


def _release_single_flight_upgrade_mutex(lock_path: Path, token: str) -> None:
    """Release the single-flight upgrade mutex if owned by ``token``."""
    lock_key = _normalize_lock_key(lock_path)
    with _SINGLE_FLIGHT_THREAD_LOCK:
        entry = _SINGLE_FLIGHT_IN_FLIGHT.get(lock_key)
        if isinstance(entry, dict) and entry.get("token") == token:
            _SINGLE_FLIGHT_IN_FLIGHT.pop(lock_key, None)
    current = _read_lock_holder(lock_path)
    if isinstance(current, dict) and current.get("token") == token:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def acquire_single_flight_upgrade_mutex(
    lock_path: Path,
    *,
    metadata: dict[str, Any] | None = None,
    stale_after_sec: float = 1800.0,
) -> tuple[bool, dict[str, Any]]:
    """Acquire a PID-liveness- and thread-safe single-flight upgrade mutex.

    Returns ``(acquired, holder_metadata)``. When another live thread in the same
    process or another live OS process holds ``lock_path``, returns
    ``(False, holder_metadata)``. Stale lock files (dead PID, PID-reuse birth
    mismatch, unreadable/empty, or older than ``stale_after_sec``) are unlinked
    and reclaimed atomically.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_key = _normalize_lock_key(lock_path)
    token = os.urandom(8).hex()
    my_pid = os.getpid()
    my_birth = _process_birth_time(my_pid)
    payload: dict[str, Any] = {
        "pid": my_pid,
        "birth_time": my_birth,
        "created_ts": time.time(),
        "acquired_utc": _utc_now_iso(),
        "started_monotonic_ns": time.monotonic_ns(),
        "token": token,
    }
    if metadata:
        for k, v in metadata.items():
            if k not in payload:
                payload[k] = v
    encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")

    # 1. In-process thread-safe coalescing (handles concurrent threads sharing the same PID).
    with _SINGLE_FLIGHT_THREAD_LOCK:
        existing = _SINGLE_FLIGHT_IN_FLIGHT.get(lock_key)
        if isinstance(existing, dict):
            return (False, dict(existing))
        _SINGLE_FLIGHT_IN_FLIGHT[lock_key] = dict(payload)

    # 2. Cross-process atomic lock acquisition via O_CREAT | O_EXCL | O_WRONLY.
    acquired = False
    holder: dict[str, Any] = {}
    try:
        for _attempt in range(3):
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                raw_holder = _read_lock_holder(lock_path)
                is_stale = _is_lock_holder_stale(raw_holder)
                if not is_stale:
                    now_ts = time.time()
                    created_ts = raw_holder.get("created_ts") if isinstance(raw_holder, dict) else None
                    if isinstance(created_ts, (int, float)) and not isinstance(created_ts, bool):
                        if now_ts - float(created_ts) > stale_after_sec:
                            is_stale = True
                    else:
                        try:
                            if now_ts - lock_path.stat().st_mtime > stale_after_sec:
                                is_stale = True
                        except OSError:
                            is_stale = True
                if is_stale:
                    try:
                        lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    continue
                holder = dict(raw_holder) if isinstance(raw_holder, dict) else {}
                break
            try:
                os.write(fd, encoded)
            except OSError:
                os.close(fd)
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            else:
                os.close(fd)
            acquired = True
            holder = dict(payload)
            break
    finally:
        if not acquired:
            with _SINGLE_FLIGHT_THREAD_LOCK:
                entry = _SINGLE_FLIGHT_IN_FLIGHT.get(lock_key)
                if isinstance(entry, dict) and entry.get("token") == token:
                    _SINGLE_FLIGHT_IN_FLIGHT.pop(lock_key, None)

    return (acquired, holder)


@contextmanager
def single_flight_upgrade_mutex(
    lock_path: Path,
    *,
    metadata: dict[str, Any] | None = None,
    stale_after_sec: float = 1800.0,
):
    """Context manager wrapping :func:`acquire_single_flight_upgrade_mutex`."""
    acquired, holder = acquire_single_flight_upgrade_mutex(
        lock_path,
        metadata=metadata,
        stale_after_sec=stale_after_sec,
    )
    token = str(holder.get("token") or "") if acquired and isinstance(holder, dict) else ""
    try:
        yield (acquired, holder)
    finally:
        if acquired and token:
            _release_single_flight_upgrade_mutex(lock_path, token)


@contextmanager
def _self_upgrade_single_flight_lock(
    live_plugin: Path,
    *,
    metadata: dict[str, Any] | None = None,
    stale_after_sec: float = 1800.0,
):
    """Cross-platform single-flight coalescing mutex for local self-upgrade.

    Uses atomic ``os.open(..., O_CREAT | O_EXCL | O_WRONLY)`` plus an in-process
    thread registry keyed by normalized ``lock_path``. Yields ``(acquired, holder)``.
    """
    state_dir = plugin_state_dir(live_plugin.parent)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / f"{live_plugin.name}.self_upgrade.lock"
    with single_flight_upgrade_mutex(
        lock_path,
        metadata=metadata,
        stale_after_sec=stale_after_sec,
    ) as (acquired, holder):
        yield (acquired, holder)


@contextmanager
def _reentrant_plugin_lock(live_plugin: Path, *, timeout_s: float = 30.0):
    """PID + birth-time-aware reentrant plugin lock wrapping ``plugin_lock``.

    - Allows same-PID reentrant acquisition without self-deadlock.
    - Never blind-steals a live foreign PID's lock.
    - Recovers stale locks from dead PIDs or mismatched process birth-times (PID reuse).
    """
    state_dir = plugin_state_dir(live_plugin.parent)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_meta_path = state_dir / f"{live_plugin.name}.lock.json"
    lock_key = os.path.normcase(str(lock_meta_path.resolve()))
    my_pid = os.getpid()
    my_birth = _process_birth_time(my_pid)

    current_depth = _REENTRANT_LOCK_DEPTHS.get(lock_key, 0)
    if current_depth > 0:
        _REENTRANT_LOCK_DEPTHS[lock_key] = current_depth + 1
        try:
            holder = _read_lock_holder(lock_meta_path) or {}
            holder.update(
                {
                    "pid": my_pid,
                    "birth_time": my_birth,
                    "depth": current_depth + 1,
                    "updated_utc": _utc_now_iso(),
                }
            )
            try:
                tmp = lock_meta_path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(holder, indent=2) + "\n", encoding="utf-8")
                atomic_replace_with_retry(tmp, lock_meta_path)
            except OSError:
                pass
            yield lock_meta_path
        finally:
            _REENTRANT_LOCK_DEPTHS[lock_key] = max(0, _REENTRANT_LOCK_DEPTHS.get(lock_key, 1) - 1)
        return

    deadline = time.monotonic() + max(0.1, float(timeout_s))
    while True:
        holder = _read_lock_holder(lock_meta_path)
        if holder is not None and holder.get("pid") != my_pid:
            if _is_lock_holder_stale(holder):
                try:
                    lock_meta_path.unlink(missing_ok=True)
                except OSError:
                    pass
            elif time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Plugin lock held by live PID {holder.get('pid')} after {timeout_s:.1f}s: {lock_meta_path}"
                )
            else:
                time.sleep(0.05)
                continue
        break

    with plugin_lock(live_plugin):
        _REENTRANT_LOCK_DEPTHS[lock_key] = 1
        payload = {
            "pid": my_pid,
            "birth_time": my_birth,
            "depth": 1,
            "acquired_utc": _utc_now_iso(),
        }
        try:
            tmp = lock_meta_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            atomic_replace_with_retry(tmp, lock_meta_path)
        except OSError:
            pass
        try:
            yield lock_meta_path
        finally:
            _REENTRANT_LOCK_DEPTHS.pop(lock_key, None)
            try:
                lock_meta_path.unlink(missing_ok=True)
            except OSError:
                pass


def recover_interrupted_staging_generations(live_plugin: Path) -> list[str]:
    """Remove interrupted staging/backup-tmp directories before serving or starting a new swap."""
    state_dir = plugin_state_dir(live_plugin.parent)
    if not state_dir.is_dir():
        return []
    removed: list[str] = []
    prefix_staging = f"{live_plugin.name}.staging"
    prefix_backup_tmp = f"{live_plugin.name}.backup-tmp."
    for entry in state_dir.iterdir():
        name = entry.name
        if name.startswith((prefix_staging, prefix_backup_tmp)) or name.endswith(".gen-tmp"):
            try:
                if is_link(entry) or entry.is_file():
                    entry.unlink(missing_ok=True)
                elif entry.is_dir():
                    _rmtree_safe(entry)
                removed.append(str(entry))
            except OSError:
                pass
    return removed


def _stage_immutable_generation(
    staged: Path,
    live_plugin: Path,
    *,
    version: str,
    short_sha: str,
) -> dict[str, Any]:
    """Stage ``staged`` into an immutable versioned generation directory + atomic pointer manifest.

    Used when Windows sharing contention prevents atomic directory swap, avoiding any
    partial/torn in-place file overwrite of ``live_plugin``.
    """
    state_dir = plugin_state_dir(live_plugin.parent)
    generations_dir = state_dir / "generations"
    generations_dir.mkdir(parents=True, exist_ok=True)
    gen_id = f"{version}-{short_sha}-{time.time_ns()}"
    gen_dir = generations_dir / gen_id
    try:
        staged.rename(gen_dir)
    except OSError:
        shutil.copytree(
            staged,
            gen_dir,
            symlinks=False,
            ignore=_ignore_top_level_runtime_dirs(staged),
            copy_function=_copy_file_durable,
        )
        _rmtree_safe(staged)

    pointer_path = state_dir / "active_generation.json"
    pointer_payload = {
        "schema_version": "1.0",
        "pending_generation": gen_id,
        "pending_generation_path": str(gen_dir),
        "version": str(version),
        "short_sha": str(short_sha),
        "reload_required": True,
        "updated_utc": _utc_now_iso(),
    }
    tmp_ptr = pointer_path.with_suffix(".json.tmp")
    raw = (json.dumps(pointer_payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_ptr.write_bytes(raw)
    atomic_replace_with_retry(tmp_ptr, pointer_path)
    return {
        "generation_id": gen_id,
        "generation_path": str(gen_dir),
        "pointer_path": str(pointer_path),
    }


def _activate_staged_in_place_fallback(
    staged: Path,
    live: Path,
    verify: Callable[[Path], bool],
) -> None:
    """Windows WinError 32 fallback: backup live, atomically overwrite files from staged + prune, verify or roll back."""
    backup = backup_path(live)
    if is_link(live) or is_link(backup) or (backup.exists() and not backup.is_dir()):
        raise OSError("refusing in-place activation on linked or invalid plugin copy slot")
    if not live.is_dir() or not staged.is_dir():
        raise OSError("in-place activation fallback requires existing staged and live directories")

    temp_quarantine: Path | None = None
    if verify(live):
        _snapshot_dir_to_backup(live, backup)
        rollback_source = backup
    else:
        qdir = plugin_state_dir(live.parent) / "quarantine"
        qdir.mkdir(parents=True, exist_ok=True)
        temp_quarantine = qdir / f"{live.name}.quarantined.{time.time_ns()}"
        shutil.copytree(
            live,
            temp_quarantine,
            symlinks=False,
            ignore=_ignore_top_level_runtime_dirs(live),
            copy_function=_copy_file_durable,
        )
        rollback_source = backup if (backup.is_dir() and verify(backup)) else temp_quarantine

    try:
        _sync_tree_in_place(staged, live)
        _rmtree_safe(staged)
        if not verify(live):
            raise OSError("post-swap hook canary failed")
    except BaseException:
        _sync_tree_in_place(rollback_source, live)
        raise
    else:
        if temp_quarantine is not None and temp_quarantine.exists():
            _rmtree_safe(temp_quarantine)


_INACTIVE_SHIFT_STATUSES: frozenset[str] = frozenset(
    {
        "retired",
        "archived",
        "completed",
        "done",
        "closed",
        "failed",
        "rotated",
        "superseded",
        "cancelled",
        "canceled",
        "stopped",
        "dead",
        "stale",
        "expired",
        "handed_off",
    }
)
_INACTIVE_SHIFT_TIMESTAMP_FIELDS: tuple[str, ...] = (
    "retired_utc",
    "archived_utc",
    "completed_utc",
    "closed_utc",
    "ended_utc",
    "superseded_by",
)
_LIVE_SHIFT_TIMESTAMP_FIELDS: tuple[str, ...] = (
    "heartbeat_utc",
    "last_heartbeat_utc",
    "updated_utc",
    "launch_utc",
    "created_utc",
)
DEFAULT_SHIFT_LOCK_STALE_SECONDS: float = 6 * 3600.0


def _parse_iso_timestamp_seconds(raw: Any) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _is_pid_alive_safe(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ctypes.windll.kernel32.GetLastError() == 5
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == 259
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _shift_card_is_live(
    card: dict[str, Any],
    card_path: Path,
    *,
    now_ts: float,
    stale_after_seconds: float,
) -> bool:
    status = str(card.get("status") or "").strip().lower()
    if status in _INACTIVE_SHIFT_STATUSES:
        return False
    if (
        bool(card.get("retired"))
        or bool(card.get("archived"))
        or bool(card.get("done"))
        or card.get("active") is False
        or any(bool(card.get(field)) for field in _INACTIVE_SHIFT_TIMESTAMP_FIELDS)
    ):
        return False
    raw_pid = card.get("pid")
    if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
        return _is_pid_alive_safe(raw_pid)
    embedded_timestamps = [
        ts
        for field in _LIVE_SHIFT_TIMESTAMP_FIELDS
        if (ts := _parse_iso_timestamp_seconds(card.get(field))) is not None
    ]
    if embedded_timestamps:
        latest_ts = max(embedded_timestamps)
        if (now_ts - latest_ts) > stale_after_seconds:
            return False
    lock_candidates = (
        card_path.with_suffix(".lock"),
        card_path.parent / f".{card_path.stem}.lock",
    )
    for lock_path in lock_candidates:
        if lock_path.is_file():
            try:
                lock_age = now_ts - lock_path.stat().st_mtime
                if lock_age <= stale_after_seconds:
                    return True
            except OSError:
                continue
    if embedded_timestamps:
        return True
    try:
        card_age = now_ts - card_path.stat().st_mtime
    except OSError:
        return False
    return card_age <= stale_after_seconds


def check_active_shifts_for_upgrade(
    repo_root: Path | str | None = None,
    *,
    shifts_dirs: Sequence[Path | str] | None = None,
    exclude_cids: Sequence[str] = (),
    stale_after_seconds: float = DEFAULT_SHIFT_LOCK_STALE_SECONDS,
) -> dict[str, Any]:
    """Check live shift cards and lock freshness across repo ``.ops/shifts`` and configured shift dirs."""
    now_ts = time.time()
    excluded = {str(c).strip() for c in exclude_cids if str(c).strip()}
    candidate_dirs: list[Path] = []
    seen_dirs: set[str] = set()

    def _add_dir(raw: Path | str | None) -> None:
        if raw is None:
            return
        p = Path(raw).expanduser()
        key = os.path.normcase(os.path.normpath(str(p)))
        if key not in seen_dirs:
            seen_dirs.add(key)
            candidate_dirs.append(p)

    if repo_root is not None:
        root = Path(repo_root).expanduser()
        _add_dir(root / ".ops" / "shifts")
        _add_dir(root / ".ops" / "shifts" / "active")
        cfg_path = root / ".ops" / "fractalpus.json"
        if cfg_path.is_file():
            try:
                repo_cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(repo_cfg, dict):
                    paths_cfg = repo_cfg.get("paths")
                    if (
                        isinstance(paths_cfg, dict)
                        and isinstance(paths_cfg.get("shifts_dir"), str)
                        and paths_cfg["shifts_dir"].strip()
                    ):
                        _add_dir(paths_cfg["shifts_dir"].strip())
                    elif isinstance(repo_cfg.get("shifts_dir"), str) and repo_cfg["shifts_dir"].strip():
                        _add_dir(repo_cfg["shifts_dir"].strip())
            except (OSError, json.JSONDecodeError, ValueError):
                pass

    if shifts_dirs is not None:
        for sd in shifts_dirs:
            _add_dir(sd)

    active_ids: list[str] = []
    seen_ids: set[str] = set()
    inactive_ids: set[str] = set()
    for sdir in candidate_dirs:
        if not sdir.is_dir():
            continue
        try:
            entries = sorted(sdir.glob("*.json"))
        except OSError:
            continue
        for card_path in entries:
            if card_path.name.lower().endswith(".staleness.json"):
                continue
            try:
                card = json.loads(card_path.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if not isinstance(card, dict):
                continue
            shift_id = str(
                card.get("cid")
                or card.get("conversation_id")
                or card.get("slot")
                or ""
            ).strip()
            if not _shift_card_is_live(
                card,
                card_path,
                now_ts=now_ts,
                stale_after_seconds=stale_after_seconds,
            ):
                if shift_id:
                    inactive_ids.add(shift_id)
                continue
            if not shift_id:
                if not any(k in card for k in ("level", "role", "status")):
                    continue
                shift_id = card_path.stem
            if shift_id in excluded:
                continue
            if shift_id not in seen_ids:
                seen_ids.add(shift_id)
                active_ids.append(shift_id)

    active_ids = [sid for sid in active_ids if sid not in inactive_ids]
    return {
        "active_shifts": len(active_ids),
        "active_shift_ids": active_ids,
    }


def run_local_self_upgrade(
    repo_root: Path | str,
    *,
    plugins_dir: Path | str | None = None,
    skip_native: bool = False,
    rebuild_native: bool = False,
    dry_run: bool = False,
    require_main: bool = True,
    extra_interpreters: Sequence[str | Path] | None = None,
    probe_where: bool = True,
    native_bin: str | Path | None = None,
    native_sha256: str | None = None,
    blood_bin: str | Path | None = None,
    stage_dirs: Sequence[Path | str] | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
    skip_wheel: bool = False,
    receipt_path: Path | str | None = None,
    stage_mutator: Callable[[Path], None] | None = None,
    post_swap_verifier: Callable[[Path], bool] | None = None,
    shifts_dirs: Sequence[Path | str] | None = None,
    exclude_cids: Sequence[str] = (),
    force: bool = False,
    defer_if_active: bool = False,
) -> dict[str, Any]:
    """Execute the full canary-shielded local self-upgrade transaction."""
    t0 = time.perf_counter()

    def _ms_since(start: float) -> float:
        return max(0.0, round((time.perf_counter() - start) * 1000.0, 2))

    stage_timings_ms: dict[str, float] = {
        "verify_main_ms": 0.0,
        "python_discovery_ms": 0.0,
        "stage_and_canary_ms": 0.0,
        "wheel_install_ms": 0.0,
        "native_sync_ms": 0.0,
        "mcp_recycle_ms": 0.0,
        "total_ms": 0.0,
    }
    root = Path(repo_root).expanduser().resolve()
    target_plugins_dir = Path(plugins_dir).expanduser().resolve() if plugins_dir is not None else _default_plugins_dir()
    live_plugin = target_plugins_dir / "fractalpus"
    final_receipt_path = Path(receipt_path).expanduser().resolve() if receipt_path is not None else (root / _RECEIPT_REL_PATH)

    verify_start = time.perf_counter()
    meta = verify_local_main(root, require_main=require_main and is_fractalpus_source_checkout(root))
    stage_timings_ms["verify_main_ms"] = _ms_since(verify_start)
    merge_sha = meta["merge_commit_sha"]
    short_sha = meta["short_sha"]
    version = meta["version"]
    is_source_checkout = bool(meta.get("is_source_checkout", True))

    if not is_source_checkout:
        lockfile_sync: dict[str, Any] = {"ok": True, "updated": False, "reason": "dry_run"}
        if not dry_run:
            try:
                from fractalpus.upgrade_cells.local_main_sync import sync_ops_lockfile

                lockfile_sync = sync_ops_lockfile(
                    root,
                    installed_version=version,
                    commit_sha="",
                )
            except Exception as sync_exc:  # noqa: BLE001
                lockfile_sync = {"ok": False, "updated": False, "error": f"{type(sync_exc).__name__}: {sync_exc}"}
        return {
            "schema_version": _SCHEMA_VERSION,
            "ok": True,
            "skipped": True,
            "reason": "downstream_consumer_repo",
            "skipped_reason": "downstream_consumer_repo",
            "is_source_checkout": False,
            "merge_commit_sha": merge_sha,
            "version": version,
            "dirty_checkout": False,
            "consumer_dirty": bool(meta.get("consumer_dirty", False)),
            "live_swap_utc": _utc_now_iso(),
            "elapsed_s": round(time.perf_counter() - t0, 3),
            "interpreters_verified": [],
            "interpreters_skipped": [],
            "native_rebuilt": False,
            "native_sha256": None,
            "canary_5of5_ok": True,
            "native_deny_parity_ok": True,
            "rolled_back": False,
            "mcp_recycled_pids": [],
            "lockfile_sync": lockfile_sync,
            "error": None,
        }

    if defer_if_active and not force:
        shift_state = check_active_shifts_for_upgrade(
            root,
            shifts_dirs=shifts_dirs,
            exclude_cids=exclude_cids,
        )
        active_count = int(shift_state.get("active_shifts") or 0)
        if active_count > 0:
            active_ids = list(shift_state.get("active_shift_ids") or ())
            return {
                "schema_version": _SCHEMA_VERSION,
                "ok": True,
                "deferred": True,
                "status": "deferred_active_shifts",
                "reason": "active_shifts_running",
                "skipped_reason": "active_shifts_running",
                "active_shifts": active_count,
                "active_shift_ids": active_ids,
                "merge_commit_sha": merge_sha,
                "version": version,
                "dirty_checkout": bool(meta.get("dirty")),
                "live_swap_utc": _utc_now_iso(),
                "elapsed_s": round(time.perf_counter() - t0, 3),
                "interpreters_verified": [],
                "interpreters_skipped": [],
                "native_rebuilt": False,
                "native_sha256": None,
                "canary_5of5_ok": False,
                "native_deny_parity_ok": False,
                "rolled_back": False,
                "mcp_recycled_pids": [],
                "error": None,
            }

    py_disc_start = time.perf_counter()
    python_discovery_skipped: str | None = None
    if skip_wheel:
        python_discovery_skipped = "skip_wheel"
        raw_candidates: list[str] = [os.path.realpath(sys.executable)]
        if extra_interpreters:
            for item in extra_interpreters:
                text = str(item).strip()
                if text:
                    raw_candidates.append(os.path.realpath(text))
        seen_py: set[str] = set()
        interpreters: list[str] = []
        for cand in raw_candidates:
            key = os.path.normcase(cand)
            if key not in seen_py:
                seen_py.add(key)
                interpreters.append(cand)
    else:
        interpreters = discover_local_python_interpreters(
            repo_root=root,
            extra_interpreters=extra_interpreters,
            probe_where=probe_where,
        )
    stage_timings_ms["python_discovery_ms"] = _ms_since(py_disc_start)
    if not interpreters:
        raise RuntimeError("No runnable Python >= 3.10 interpreters discovered.")

    receipt: dict[str, Any] = {
        "schema_version": _SCHEMA_VERSION,
        "ok": False,
        "merge_commit_sha": merge_sha,
        "version": version,
        "dirty_checkout": bool(meta.get("dirty")),
        "live_swap_utc": _utc_now_iso(),
        "elapsed_s": 0.0,
        "stage_timings_ms": stage_timings_ms,
        "interpreters_verified": [],
        "interpreters_skipped": [],
        "native_rebuilt": False,
        "native_sha256": None,
        "canary_5of5_ok": False,
        "native_deny_parity_ok": False,
        "rolled_back": False,
        "mcp_recycled_pids": [],
        "error": None,
    }
    if python_discovery_skipped is not None:
        receipt["python_discovery_skipped"] = python_discovery_skipped

    if dry_run:
        receipt.update(
            {
                "ok": True,
                "dry_run": True,
                "elapsed_s": round(time.perf_counter() - t0, 3),
                "interpreters_verified": [{"interpreter": p, "ok": True, "dry_run": True} for p in interpreters],
                "plugins_dir": str(target_plugins_dir),
                "live_plugin": str(live_plugin),
            }
        )
        return receipt

    with _self_upgrade_single_flight_lock(
        live_plugin,
        metadata={"version": version, "merge_commit_sha": merge_sha},
    ) as (sf_acquired, sf_holder):
        if not sf_acquired:
            return {
                "schema_version": _SCHEMA_VERSION,
                "ok": True,
                "status": "coalesced_in_flight",
                "coalesced": True,
                "holder_pid": sf_holder.get("pid") if isinstance(sf_holder, dict) else None,
                "holder": dict(sf_holder) if isinstance(sf_holder, dict) else None,
                "version": version,
                "merge_commit_sha": merge_sha,
                "elapsed_s": round(time.perf_counter() - t0, 3),
            }

        wheel_info: dict[str, Any] | None = None
        native_info: dict[str, Any] | None = None
        active_native_bin = native_bin
        active_native_sha = native_sha256
        staged = staging_path(live_plugin, f"{short_sha}.{os.urandom(4).hex()}")
        staged_created = False
        swapped_copy_slot = False
        had_live_before = False
        mcp_recycled = False
        backup_slot = backup_path(live_plugin)

        def _run_mcp_recycle_once() -> None:
            nonlocal mcp_recycled
            if mcp_recycled:
                return
            mcp_start = time.perf_counter()
            recycle_info = recycle_stale_mcp_processes(
                version,
                process_lister=process_lister,
                process_killer=process_killer,
            )
            stage_timings_ms["mcp_recycle_ms"] = _ms_since(mcp_start)
            mcp_recycled = True
            receipt["mcp_recycled_pids"] = list(recycle_info["recycled_pids"])
            if recycle_info["errors"]:
                receipt["mcp_recycle_errors"] = list(recycle_info["errors"])
            if os.name == "nt" and recycle_info["recycled_pids"] and process_killer is None:
                time.sleep(0.25)

        def _rollback_swapped_plugin() -> None:
            if not swapped_copy_slot or is_link(live_plugin):
                return
            try:
                if not had_live_before:
                    if live_plugin.exists():
                        shutil.rmtree(live_plugin)
                    if not live_plugin.exists():
                        receipt["rolled_back"] = True
                    else:
                        receipt["rollback_error"] = f"fresh install removal incomplete: {live_plugin}"
                elif backup_slot.exists() and not is_link(backup_slot):
                    try:
                        quarantine_and_restore(live_plugin, backup_slot)
                    except OSError as q_exc:
                        if not (_is_dir_lock_error(q_exc) and live_plugin.is_dir() and not is_link(live_plugin)):
                            raise
                        _sync_tree_in_place(backup_slot, live_plugin)
                    receipt["rolled_back"] = True
            except OSError as rb_exc:
                receipt["rollback_error"] = f"{type(rb_exc).__name__}: {rb_exc}"

        try:
            # 1. Acquire plugin_lock FIRST, evict any shadow plugin dirs out of plugins_dir,
            # stage & run preflight canaries, recycle stale MCP PIDs before swap,
            # and activate plugin atomically (with Windows WinError 32 in-place fallback) before mutating wheels or native binaries.
            target_plugins_dir.mkdir(parents=True, exist_ok=True)
            evicted_shadows = evict_shadow_plugin_dirs(target_plugins_dir)
            if evicted_shadows:
                receipt["evicted_shadow_plugins"] = evicted_shadows
            with _reentrant_plugin_lock(live_plugin):
                recovered_staging = recover_interrupted_staging_generations(live_plugin)
                if recovered_staging:
                    receipt["recovered_interrupted_staging"] = recovered_staging
                if is_link(live_plugin):
                    # Do not destructively rename a linked dev slot; verify live target directly.
                    verify_info = _verify_plugin_slot(
                        live_plugin,
                        interpreters,
                        native_bin=active_native_bin,
                        native_sha256=active_native_sha,
                    )
                    receipt["canary_5of5_ok"] = bool(verify_info["canary_5of5_ok"])
                    receipt["native_deny_parity_ok"] = bool(verify_info["native_deny_parity_ok"])
                    receipt["stripped_path_canary_ok"] = bool(verify_info.get("stripped_path_canary_ok", True))
                    receipt["stripped_path_failure_kind"] = str(
                        verify_info.get("stripped_path_failure_kind")
                        or ("ok" if receipt["stripped_path_canary_ok"] else "genuine_breakage")
                    )
                    receipt["slot_mode"] = "linked"
                    if not verify_info["ok"]:
                        stripped_failures = _format_stripped_path_canary_failures(verify_info)
                        stripped_suffix = (
                            f", stripped_path_failures={stripped_failures}" if stripped_failures else ""
                        )
                        stripped_note = _format_stripped_path_failure_note(verify_info)
                        raise RuntimeError(
                            f"Linked plugin canary failed: violations={verify_info['violations']}, "
                            f"canary_5of5_ok={verify_info['canary_5of5_ok']}, "
                            f"native_deny_parity_ok={verify_info['native_deny_parity_ok']}, "
                            f"stripped_path_canary_ok={verify_info.get('stripped_path_canary_ok', True)}"
                            f"{stripped_note}"
                            f"{stripped_suffix}"
                        )
                else:
                    had_live_before = live_plugin.exists()
                    staged.mkdir(parents=True, exist_ok=False)
                    staged_created = True
                    _copy_plugin_tree(
                        root,
                        staged,
                        commit_sha=merge_sha,
                        version=version,
                        python_exe=interpreters[0],
                        create_dir=False,
                    )
                    if stage_mutator is not None:
                        stage_mutator(staged)

                    preflight = _verify_plugin_slot(
                        staged,
                        interpreters,
                        native_bin=active_native_bin,
                        native_sha256=active_native_sha,
                    )
                    receipt["canary_5of5_ok"] = bool(preflight["canary_5of5_ok"])
                    receipt["native_deny_parity_ok"] = bool(preflight["native_deny_parity_ok"])
                    receipt["stripped_path_canary_ok"] = bool(preflight.get("stripped_path_canary_ok", True))
                    receipt["stripped_path_failure_kind"] = str(
                        preflight.get("stripped_path_failure_kind")
                        or ("ok" if receipt["stripped_path_canary_ok"] else "genuine_breakage")
                    )
                    receipt["slot_mode"] = "copy"

                    if not preflight["ok"]:
                        receipt["rolled_back"] = True
                        stripped_failures = _format_stripped_path_canary_failures(preflight)
                        stripped_suffix = (
                            f", stripped_path_failures={stripped_failures}" if stripped_failures else ""
                        )
                        stripped_note = _format_stripped_path_failure_note(preflight)
                        raise RuntimeError(
                            f"Staged plugin canary failed: violations={preflight['violations']}, "
                            f"canary_5of5_ok={preflight['canary_5of5_ok']}, "
                            f"native_deny_parity_ok={preflight['native_deny_parity_ok']}, "
                            f"stripped_path_canary_ok={preflight.get('stripped_path_canary_ok', True)}"
                            f"{stripped_note}"
                            f"{stripped_suffix}"
                        )

                    # Remove any canary-generated runtime state (e.g. staged/.ops/intel_cache/intel_cache.sqlite)
                    # so it is never carried into the live plugin swap or collides with locked live SQLite files.
                    _rmtree_safe(staged / ".ops")

                    # Recycle stale fractalpus mcp serve PIDs BEFORE renaming live_plugin so open cwd handles release.
                    _run_mcp_recycle_once()

                    def _verify_for_swap(candidate_path: Path) -> bool:
                        res = _verify_plugin_slot(
                            candidate_path,
                            interpreters,
                            native_bin=active_native_bin,
                            native_sha256=active_native_sha,
                        )
                        if not res["ok"]:
                            return False
                        # Only invoke post_swap_verifier after `staged` has been activated onto `live`.
                        if (
                            post_swap_verifier is not None
                            and not staged.exists()
                            and candidate_path.resolve() == live_plugin.resolve()
                        ):
                            return bool(post_swap_verifier(candidate_path))
                        return True

                    try:
                        activate_staged_plugin(staged, live_plugin, _verify_for_swap)
                        receipt["swap_strategy"] = "atomic_rename"
                    except OSError as swap_exc:
                        if (
                            _is_dir_lock_error(swap_exc)
                            and live_plugin.is_dir()
                            and staged.is_dir()
                            and not is_link(live_plugin)
                        ):
                            try:
                                gen_info = _stage_immutable_generation(
                                    staged,
                                    live_plugin,
                                    version=version,
                                    short_sha=short_sha,
                                )
                                receipt["swap_strategy"] = "deferred_immutable_generation"
                                receipt["deferred_due_to_lock"] = True
                                receipt["staged_generation_id"] = gen_info["generation_id"]
                                receipt["staged_generation_path"] = gen_info["generation_path"]
                                receipt["generation_pointer_path"] = gen_info["pointer_path"]
                                receipt["reload_required"] = True
                                staged_created = False
                            except BaseException:
                                receipt["rolled_back"] = True
                                raise
                        else:
                            receipt["rolled_back"] = True
                            raise
                    except BaseException:
                        receipt["rolled_back"] = True
                        raise

                    swapped_copy_slot = True
                    receipt["prev_known_good"] = str(backup_slot) if backup_slot.exists() else None

                # 2. Reuse SHA-matched wheel or build once & install across all discovered interpreters in parallel.
                if not skip_wheel:
                    try:
                        cached_wheel = _read_cached_wheel_info(
                            root,
                            merge_commit_sha=merge_sha,
                            version=version,
                            dirty=bool(meta.get("dirty")),
                        )
                        if cached_wheel is not None:
                            wheel_info = cached_wheel
                            receipt["wheel_reused"] = True
                            install_results = install_wheel_across_interpreters(
                                wheel_info["wheel_path"],
                                interpreters,
                                expected_version=version,
                                expected_commit_sha=merge_sha,
                            )
                        else:
                            receipt["wheel_reused"] = False
                            with tempfile.TemporaryDirectory(prefix="fractalpus-local-whl-") as wheel_dir:
                                wheel_info = build_wheel_once(root, wheel_dir, python_exe=interpreters[0])
                                if not meta.get("dirty"):
                                    _cache_built_wheel(root, wheel_info)
                                install_results = install_wheel_across_interpreters(
                                    wheel_info["wheel_path"],
                                    interpreters,
                                    expected_version=version,
                                    expected_commit_sha=merge_sha,
                                )
                        required_canonical: set[str] = {
                            os.path.normcase(os.path.realpath(sys.executable))
                        }
                        for req_item in (*(extra_interpreters or ()), *_read_configured_interpreters(root)):
                            req_text = str(req_item).strip()
                            if req_text:
                                required_canonical.add(os.path.normcase(os.path.realpath(req_text)))

                        verified_rows: list[dict[str, Any]] = []
                        skipped_rows: list[dict[str, Any]] = []
                        failed_installs: list[dict[str, Any]] = []
                        succeeded_canons: set[str] = set()
                        interp_canons: set[str] = {
                            os.path.normcase(os.path.realpath(p)) for p in interpreters
                        }
                        sys_canon = os.path.normcase(os.path.realpath(sys.executable))

                        for row in install_results:
                            interp_raw = str(row.get("interpreter") or "")
                            interp_canon = os.path.normcase(os.path.realpath(interp_raw)) if interp_raw else ""
                            if row.get("ok"):
                                verified_rows.append(row)
                                if interp_canon:
                                    succeeded_canons.add(interp_canon)
                            elif (
                                (
                                    bool(row.get("pep668_externally_managed"))
                                    or _is_pep668_pip_error(row.get("error"))
                                )
                                and interp_canon not in required_canonical
                            ):
                                skipped_rows.append(
                                    {
                                        "interpreter": interp_raw,
                                        "reason": "externally_managed_pep668",
                                        "error": row.get("error"),
                                    }
                                )
                            else:
                                verified_rows.append(row)
                                failed_installs.append(row)

                        receipt["interpreters_verified"] = verified_rows
                        receipt["interpreters_skipped"] = skipped_rows

                        if failed_installs:
                            raise RuntimeError(
                                f"Wheel install/verify failed on {len(failed_installs)} interpreter(s): "
                                f"{failed_installs[0].get('interpreter')}: {failed_installs[0].get('error')}"
                            )
                        if not succeeded_canons:
                            raise RuntimeError(
                                "Wheel install/verify succeeded on 0 interpreters (all skipped or failed)."
                            )
                        if sys_canon in interp_canons and sys_canon not in succeeded_canons:
                            raise RuntimeError(
                                f"Wheel install/verify did not succeed on active interpreter: {sys.executable}"
                            )
                    except Exception:
                        _rollback_swapped_plugin()
                        raise
                else:
                    receipt["interpreters_verified"] = [
                        {"interpreter": p, "ok": True, "skipped_wheel": True} for p in interpreters
                    ]

                # 3. Optional native Blood rebuild + atomic staging (after plugin & wheel verified).
                if not skip_native:
                    try:
                        native_info = build_and_stage_native_blood(
                            root,
                            stage_dirs=stage_dirs,
                            blood_bin=blood_bin,
                            force_rebuild=rebuild_native,
                        )
                        if not native_info.get("ok"):
                            raise RuntimeError(str(native_info.get("error") or "native Blood build failed"))
                        receipt["native_rebuilt"] = bool(native_info.get("rebuilt"))
                        receipt["native_sha256"] = native_info.get("sha256")
                        if active_native_bin is None and native_info.get("binary_path"):
                            active_native_bin = native_info["binary_path"]
                            active_native_sha = native_info.get("sha256")
                            post_native = run_native_deny_parity_canary(
                                live_plugin,
                                python_exe=interpreters[0],
                                native_bin=active_native_bin,
                                native_sha256=active_native_sha,
                            )
                            receipt["native_deny_parity_ok"] = bool(post_native.get("ok"))
                            if not post_native.get("ok"):
                                raise RuntimeError(
                                    f"Post-native deny-parity canary failed: {post_native}"
                                )
                    except Exception:
                        _rollback_swapped_plugin()
                        raise

                if active_native_bin is not None:
                    receipt["native_path_sync"] = ensure_native_binary_on_path(active_native_bin)

                # 4. Recycle stale/lagging fractalpus mcp serve processes if not already recycled pre-swap (e.g. linked slot).
                _run_mcp_recycle_once()
                receipt["live_swap_utc"] = _utc_now_iso()
                if wheel_info is not None:
                    receipt["wheel_name"] = wheel_info["wheel_name"]
                    receipt["wheel_sha256"] = wheel_info["wheel_sha256"]
                elapsed_now = round(time.perf_counter() - t0, 3)
                receipt["elapsed_s"] = elapsed_now
                receipt["budget_seconds"] = DEFAULT_UPGRADE_BUDGET_SECONDS
                receipt["within_budget_180s"] = elapsed_now < DEFAULT_UPGRADE_BUDGET_SECONDS

                # 5. Fenced UNDER _reentrant_plugin_lock: update activation receipt, lockfile sync,
                #    monotonic CAS upgrade epoch (upgrader role only), and emit replan event.
                prev_sha = _read_last_receipt_sha(root)
                try:
                    from fractalpus.upgrade_cells.activation_receipt import (
                        build_activation_receipt,
                        write_activation_receipts,
                    )

                    py_map: dict[str, dict[str, Any]] = {}
                    for row in receipt.get("interpreters_verified") or []:
                        if isinstance(row, dict) and row.get("interpreter"):
                            py_map[str(row["interpreter"])] = {
                                "interpreter": str(row["interpreter"]),
                                "ok": bool(row.get("ok")),
                                "version": str(row.get("version") or version),
                                "is_site_packages": bool(row.get("is_site_packages", not row.get("skipped_wheel"))),
                                "error": str(row.get("error") or ""),
                            }
                    act_receipt = build_activation_receipt(
                        activated_version=version,
                        activated_commit_sha=merge_sha,
                        python_site_packages=py_map,
                        plugin_json_version=version,
                        native_binary_sha256=str(receipt.get("native_sha256") or active_native_sha or ""),
                        recycled_mcp_pids=list(receipt.get("mcp_recycled_pids") or []),
                        activated_utc=str(receipt["live_swap_utc"]),
                        source="local_main",
                    )
                    receipt["activation_receipt_written"] = write_activation_receipts(
                        act_receipt,
                        repo_root=root,
                        plugins_dir=target_plugins_dir if receipt.get("slot_mode") == "copy" else None,
                    )
                    from fractalpus.upgrade_cells.local_main_sync import (
                        sync_ops_lockfile,
                    )

                    receipt["lockfile_sync"] = sync_ops_lockfile(
                        root,
                        installed_version=version,
                        commit_sha=merge_sha,
                    )
                except Exception as act_exc:  # noqa: BLE001
                    receipt["activation_receipt_error"] = f"{type(act_exc).__name__}: {act_exc}"

                observed_epoch: int | None = None
                skipped_unchanged = False
                try:
                    from fractalpus.mcp_server.live_state import (
                        read_upgrade_epoch,
                        stamp_mcp_server_live_epoch,
                        stamp_upgrade_epoch,
                    )

                    current_epoch_data = read_upgrade_epoch(root)
                    expected_epoch = 0
                    if isinstance(current_epoch_data, dict):
                        raw_ep = current_epoch_data.get("upgrade_epoch")
                        if isinstance(raw_ep, int) and not isinstance(raw_ep, bool) and raw_ep >= 0:
                            expected_epoch = raw_ep

                    epoch_info = stamp_upgrade_epoch(
                        root,
                        version=version,
                        commit_sha=merge_sha,
                        native_binary_sha256=str(receipt.get("native_sha256") or active_native_sha or ""),
                        wheel_sha256=str(receipt.get("wheel_sha256") or ""),
                        expected_epoch=expected_epoch,
                        skip_if_unchanged=True,
                        pending_generation=True,
                        source="local_self_upgrade",
                    )
                    observed_epoch = int(epoch_info["upgrade_epoch"])
                    skipped_unchanged = bool(epoch_info.get("skipped_unchanged"))
                    receipt["observed_upgrade_epoch"] = observed_epoch
                    receipt["observed_upgrade_epoch_sha256"] = epoch_info["upgrade_epoch_sha256"]
                    receipt["epoch_bump_skipped_unchanged"] = skipped_unchanged
                    stamp_mcp_server_live_epoch(
                        root,
                        observed_upgrade_epoch=observed_epoch,
                        observed_upgrade_epoch_sha256=epoch_info["upgrade_epoch_sha256"],
                        commit_sha=merge_sha,
                        native_binary_sha256=str(receipt.get("native_sha256") or active_native_sha or ""),
                        wheel_sha256=str(receipt.get("wheel_sha256") or ""),
                        version=version,
                        mark_reload_required=True,
                        caller_role="upgrader",
                    )
                    receipt["reload_required"] = True
                except Exception as ep_exc:
                    receipt["upgrade_epoch_error"] = f"{type(ep_exc).__name__}: {ep_exc}"
                    receipt["ok"] = False
                    raise RuntimeError(
                        f"Upgrade epoch publication failed: {type(ep_exc).__name__}: {ep_exc}"
                    ) from ep_exc

                # Only mark ok=True AFTER fenced monotonic CAS epoch publication succeeds.
                receipt["ok"] = True

                if not skipped_unchanged:
                    try:
                        evt = emit_self_upgrade_activated_event(
                            root,
                            version=version,
                            merge_commit_sha=merge_sha,
                            previous_commit_sha=prev_sha,
                            native_binary_sha256=str(receipt.get("native_sha256") or active_native_sha or ""),
                            observed_upgrade_epoch=observed_epoch,
                            elapsed_s=elapsed_now,
                            within_budget=bool(receipt["within_budget_180s"]),
                        )
                        receipt["replan_event_id"] = evt["event_id"]
                        receipt["replan_event_path"] = evt["event_path"]
                    except Exception as evt_exc:  # noqa: BLE001
                        receipt["replan_event_error"] = f"{type(evt_exc).__name__}: {evt_exc}"
        except Exception as exc:  # noqa: BLE001
            receipt["ok"] = False
            receipt["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if staged_created and (staged.exists() or is_link(staged)):
                _rmtree_safe(staged)
            receipt["elapsed_s"] = round(time.perf_counter() - t0, 3)
            stage_timings_ms["total_ms"] = _ms_since(t0)
            _append_receipt(final_receipt_path, receipt)

        return receipt


class SlotStoreProtocol(Protocol):
    """Duck-typed slot-store interface for Strangler-Fig delegation (CJ-2 #8400)."""

    def stage_release(self, *args: Any, **kwargs: Any) -> dict[str, Any]: ...

    def activate_release(self, *args: Any, **kwargs: Any) -> dict[str, Any]: ...

    def rollback(self, *args: Any, **kwargs: Any) -> dict[str, Any]: ...


class RollbackJournalProtocol(Protocol):
    """Duck-typed rollback journal interface for Strangler-Fig delegation (CJ-2 #8400)."""

    def record(self, event: str, payload: dict[str, Any]) -> Any: ...


def _load_default_slot_store(state_dir: Path) -> SlotStoreProtocol:
    """Lazily import ``fractalpus.upgrade_cells.slot_store.SlotStore``."""
    from fractalpus.upgrade_cells.slot_store import SlotStore

    return SlotStore(state_dir)


def _load_default_rollback_journal(state_dir: Path) -> RollbackJournalProtocol:
    """Lazily import ``fractalpus.upgrade_cells.rollback_journal.RollbackJournal``."""
    from fractalpus.upgrade_cells.rollback_journal import RollbackJournal

    return RollbackJournal(state_dir)


def _resolve_slot_lock_and_state(
    *,
    lock_path: Path | None,
    state_dir: Path | None,
) -> tuple[Path, Path]:
    base_state = (
        Path(state_dir)
        if state_dir is not None
        else plugin_state_dir(_default_plugins_dir())
    )
    eff_lock = (
        Path(lock_path)
        if lock_path is not None
        else base_state / "fractalpus.self_upgrade.lock"
    )
    return eff_lock, base_state


def activate_release_slot(
    release_id: str,
    *,
    lock_path: Path | None = None,
    state_dir: Path | None = None,
    source_path: Path | None = None,
    metadata: dict[str, Any] | None = None,
    canary_fn: Callable[[str, dict[str, Any]], bool] | None = None,
    slot_store: SlotStoreProtocol | None = None,
    rollback_journal: RollbackJournalProtocol | None = None,
    stale_after_sec: float = 1800.0,
) -> dict[str, Any]:
    """Stage, activate, and canary-verify a release slot under the single-flight mutex.

    Delegates slot operations to ``SlotStore`` and ``RollbackJournal`` via lazy import
    or injected test doubles. When another live thread or process already holds the
    single-flight mutex, returns ``{"ok": True, "status": "coalesced", "coalesced": True, ...}``.
    """
    t0 = time.perf_counter()
    eff_lock, eff_state = _resolve_slot_lock_and_state(
        lock_path=lock_path,
        state_dir=state_dir,
    )
    with single_flight_upgrade_mutex(
        eff_lock,
        metadata={"release_id": release_id, "op": "activate_release_slot"},
        stale_after_sec=stale_after_sec,
    ) as (acquired, holder):
        if not acquired:
            return {
                "schema_version": _SCHEMA_VERSION,
                "ok": True,
                "status": "coalesced",
                "coalesced": True,
                "release_id": release_id,
                "holder_pid": holder.get("pid") if isinstance(holder, dict) else None,
                "holder": dict(holder) if isinstance(holder, dict) else None,
                "elapsed_s": round(time.perf_counter() - t0, 3),
            }

        store = slot_store if slot_store is not None else _load_default_slot_store(eff_state)
        journal = (
            rollback_journal
            if rollback_journal is not None
            else _load_default_rollback_journal(eff_state)
        )
        meta = dict(metadata) if metadata is not None else {}

        stage_res = store.stage_release(
            release_id=release_id,
            source_path=source_path,
            metadata=meta,
        )
        journal.record(
            "stage_release",
            {"release_id": release_id, "stage": stage_res, "ts_utc": _utc_now_iso()},
        )

        activate_res = store.activate_release(
            release_id=release_id,
            metadata=meta,
        )
        journal.record(
            "activate_release",
            {"release_id": release_id, "activation": activate_res, "ts_utc": _utc_now_iso()},
        )

        canary_ok = True
        canary_error: str | None = None
        if canary_fn is not None:
            try:
                canary_ok = bool(canary_fn(release_id, activate_res))
            except Exception as exc:  # noqa: BLE001
                canary_ok = False
                canary_error = f"{type(exc).__name__}: {exc}"

        if not canary_ok:
            rollback_res = store.rollback(
                to_release_id=None,
                reason=canary_error or "canary_failed",
            )
            journal.record(
                "rollback",
                {
                    "release_id": release_id,
                    "reason": canary_error or "canary_failed",
                    "rollback": rollback_res,
                    "ts_utc": _utc_now_iso(),
                },
            )
            return {
                "schema_version": _SCHEMA_VERSION,
                "ok": False,
                "status": "rolled_back",
                "coalesced": False,
                "rolled_back": True,
                "canary_ok": False,
                "canary_error": canary_error,
                "release_id": release_id,
                "stage": stage_res,
                "activation": activate_res,
                "rollback": rollback_res,
                "elapsed_s": round(time.perf_counter() - t0, 3),
            }

        return {
            "schema_version": _SCHEMA_VERSION,
            "ok": True,
            "status": "activated",
            "coalesced": False,
            "rolled_back": False,
            "canary_ok": True,
            "release_id": release_id,
            "stage": stage_res,
            "activation": activate_res,
            "elapsed_s": round(time.perf_counter() - t0, 3),
        }


def rollback_release_slot(
    *,
    to_release_id: str | None = None,
    reason: str = "manual_rollback",
    lock_path: Path | None = None,
    state_dir: Path | None = None,
    slot_store: SlotStoreProtocol | None = None,
    rollback_journal: RollbackJournalProtocol | None = None,
    stale_after_sec: float = 1800.0,
) -> dict[str, Any]:
    """Roll back the active release slot under the single-flight upgrade mutex."""
    t0 = time.perf_counter()
    eff_lock, eff_state = _resolve_slot_lock_and_state(
        lock_path=lock_path,
        state_dir=state_dir,
    )
    with single_flight_upgrade_mutex(
        eff_lock,
        metadata={"to_release_id": to_release_id, "op": "rollback_release_slot"},
        stale_after_sec=stale_after_sec,
    ) as (acquired, holder):
        if not acquired:
            return {
                "schema_version": _SCHEMA_VERSION,
                "ok": True,
                "status": "coalesced",
                "coalesced": True,
                "to_release_id": to_release_id,
                "holder_pid": holder.get("pid") if isinstance(holder, dict) else None,
                "holder": dict(holder) if isinstance(holder, dict) else None,
                "elapsed_s": round(time.perf_counter() - t0, 3),
            }

        store = slot_store if slot_store is not None else _load_default_slot_store(eff_state)
        journal = (
            rollback_journal
            if rollback_journal is not None
            else _load_default_rollback_journal(eff_state)
        )
        rollback_res = store.rollback(
            to_release_id=to_release_id,
            reason=reason,
        )
        journal.record(
            "rollback",
            {
                "to_release_id": to_release_id,
                "reason": reason,
                "rollback": rollback_res,
                "ts_utc": _utc_now_iso(),
            },
        )
        return {
            "schema_version": _SCHEMA_VERSION,
            "ok": True,
            "status": "rolled_back",
            "coalesced": False,
            "rolled_back": True,
            "to_release_id": to_release_id,
            "reason": reason,
            "rollback": rollback_res,
            "elapsed_s": round(time.perf_counter() - t0, 3),
        }


def run_local_self_upgrade_cli(args: argparse.Namespace) -> int:
    """CLI handler invoked when ``fractalpus upgrade --local-main`` is passed."""
    raw_repo = getattr(args, "repo_root", None) or getattr(args, "repo", None)
    repo_root = Path(raw_repo).expanduser().resolve() if raw_repo else Path.cwd().resolve()
    plugins_dir = getattr(args, "plugins_dir", None)
    skip_wheel = bool(getattr(args, "skip_wheel", False))
    skip_native = bool(getattr(args, "skip_native", False))
    rebuild_native = bool(getattr(args, "rebuild_native", False))
    dry_run = bool(getattr(args, "dry_run", False))
    force = bool(getattr(args, "force", False))
    defer_if_active = bool(getattr(args, "defer_if_active", False))
    as_json = bool(getattr(args, "json", False))

    try:
        receipt = run_local_self_upgrade(
            repo_root,
            plugins_dir=plugins_dir,
            skip_wheel=skip_wheel,
            skip_native=skip_native,
            rebuild_native=rebuild_native,
            dry_run=dry_run,
            force=force,
            defer_if_active=defer_if_active,
        )
    except Exception as exc:  # noqa: BLE001
        err_payload = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
        if as_json:
            print(json.dumps(err_payload, indent=2))
        else:
            print(f"[local-upgrade] FAILED: {err_payload['error']}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(receipt, indent=2))
    else:
        status = "OK" if receipt.get("ok") else "FAILED"
        print(
            f"[local-upgrade] {status} version={receipt.get('version')} "
            f"sha={str(receipt.get('merge_commit_sha') or '')[:8]} "
            f"elapsed={receipt.get('elapsed_s')}s "
            f"canary5={receipt.get('canary_5of5_ok')} "
            f"native_parity={receipt.get('native_deny_parity_ok')} "
            f"rolled_back={receipt.get('rolled_back')}"
        )
        if receipt.get("error"):
            print(f"  error: {receipt['error']}", file=sys.stderr)
    return 0 if receipt.get("ok") else 1
