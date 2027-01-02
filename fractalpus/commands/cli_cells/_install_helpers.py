"""Filesystem and install-mode helpers for Fractalpus CLI cells."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import _cli_attr, _read_plugin_meta
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs


def _default_plugins_parent_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins"


def _default_plugins_dir() -> Path:
    return _cli_attr("_default_plugins_parent_dir", _default_plugins_parent_dir)() / "fractalpus"


def _absolute_no_follow(raw: Path) -> Path:
    """Return an absolute path without resolving a final symlink/junction component."""
    expanded = raw.expanduser()
    if expanded.name:
        return expanded.parent.resolve() / expanded.name
    return expanded.resolve()


def _is_junction(path: Path) -> bool:
    """Return True if *path* is a Windows NTFS directory junction."""
    if hasattr(os.path, "isjunction"):
        try:
            if os.path.isjunction(path):
                return True
        except OSError:
            pass
    if os.name != "nt":
        return False
    # Python 3.10-3.11 fallback: inspect reparse point attribute without following links.
    try:
        st = os.lstat(path)
    except OSError:
        return False
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if not (file_attrs & reparse_flag):
        return False
    reparse_tag = getattr(st, "st_reparse_tag", None)
    mount_point_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    if reparse_tag is not None:
        return reparse_tag == mount_point_tag
    if stat.S_ISLNK(st.st_mode):
        return False
    try:
        os.readlink(path)
        return True
    except OSError:
        return False


def _strip_win_extended_prefix(raw: str) -> str:
    if os.name == "nt":
        if raw.startswith("\\\\?\\UNC\\"):
            return "\\\\" + raw[len("\\\\?\\UNC\\") :]
        if raw.startswith("\\\\?\\"):
            return raw[len("\\\\?\\") :]
    return raw


def _read_link_target(path: Path) -> str | None:
    try:
        target = os.readlink(path)
    except OSError:
        return None
    return _strip_win_extended_prefix(target)


def _detect_install_mode(path: Path) -> str:
    if _is_junction(path):
        return "junction"
    if path.is_symlink():
        return "symlink"
    if path.exists():
        return "copy"
    return "not_installed"


def _same_path(a: Path, b: Path) -> bool:
    try:
        ra = os.path.normcase(os.path.normpath(str(a.resolve())))
        rb = os.path.normcase(os.path.normpath(str(b.resolve())))
        return ra == rb
    except OSError:
        return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(os.path.normpath(str(b)))


_INSTALL_MARKER_FILE = ".fractalpus-managed"

_COPY_EXCLUDED_DIR_NAMES: tuple[str, ...] = (
    ".git",
    ".ops",
    "dist",
    "build",
    "node_modules",
    ".tmp",
    "__pycache__",
    ".pytest_cache",
    "venv",
    ".venv",
)
_COPY_EXCLUDED_FILE_PATTERNS: tuple[str, ...] = (
    "fractalpus-*",
    "~*",
    "*.pyc",
    "*.pyo",
    "*.pyd",
    "*.tmp",
    "*.egg-info",
)
_COPY_IGNORE_PATTERNS: tuple[str, ...] = (
    *_COPY_EXCLUDED_DIR_NAMES,
    *_COPY_EXCLUDED_FILE_PATTERNS,
)


def _robocopy_stage_dir(
    src_dir: Path,
    dst_dir: Path,
    *,
    exclude_dirs: tuple[str, ...] = _COPY_EXCLUDED_DIR_NAMES,
    exclude_files: tuple[str, ...] = _COPY_EXCLUDED_FILE_PATTERNS,
) -> int:
    """Copy ``src_dir`` into ``dst_dir`` via Windows ``robocopy /E /XJ /MT:16 /R:1 /W:0``.

    Robocopy exit codes ``0..7`` indicate success (no change / copied / extras);
    exit codes ``>= 8`` indicate a real I/O or copy failure and raise ``OSError``.
    """
    dst_dir.mkdir(parents=True, exist_ok=True)
    xd_args = (*exclude_dirs, "fractalpus-*", "~*", "*.egg-info")
    cmd = [
        "robocopy",
        str(src_dir),
        str(dst_dir),
        "/E",
        "/XJ",
        "/MT:16",
        "/R:1",
        "/W:0",
        "/NFL",
        "/NDL",
        "/NJH",
        "/NJS",
        "/NP",
    ]
    if xd_args:
        cmd.append("/XD")
        cmd.extend(xd_args)
    if exclude_files:
        cmd.append("/XF")
        cmd.extend(exclude_files)
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
        **headless_subprocess_kwargs(),
    )
    if proc.returncode >= 8:
        detail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise OSError(f"robocopy stage copy failed (rc={proc.returncode}): {detail}")
    return proc.returncode


def _stage_copy_tree(src_dir: Path, dst_dir: Path) -> str:
    """Stage ``src_dir`` into ``dst_dir`` excluding non-runtime debris.

    Uses multi-threaded Windows ``robocopy /E /XJ /MT:16 /R:1 /W:0`` when available,
    falling back to pure-Python ``shutil.copytree(..., ignore=...)`` on POSIX or
    when ``robocopy`` is absent. Returns ``"robocopy"`` or ``"copytree"``.
    """
    if os.name == "nt" and shutil.which("robocopy"):
        try:
            _robocopy_stage_dir(src_dir, dst_dir)
            return "robocopy"
        except FileNotFoundError:
            pass
    ignore = shutil.ignore_patterns(*_COPY_IGNORE_PATTERNS)
    shutil.copytree(
        src_dir,
        dst_dir,
        ignore=ignore,
        dirs_exist_ok=True,
        copy_function=shutil.copy2,
    )
    return "copytree"


def _norm_abs_path(path: Path) -> str:
    """Return a normalized, case-folded absolute real path string."""
    return os.path.normcase(os.path.normpath(os.path.realpath(str(path))))


def _norm_no_follow(path: Path) -> str:
    """Return a normalized, case-folded path string without following the final component."""
    return os.path.normcase(os.path.normpath(str(_absolute_no_follow(path))))


def _is_same_or_within_norm(child_norm: str, parent_norm: str) -> bool:
    """Return True if *child_norm* equals or is nested inside *parent_norm*."""
    if child_norm == parent_norm:
        return True
    try:
        return os.path.commonpath([child_norm, parent_norm]) == parent_norm
    except ValueError:
        return False


def _is_managed_install_target(path: Path) -> bool:
    """Return True if *path* is a symlink/junction or a Fractalpus-managed plugin directory."""
    if _is_junction(path) or path.is_symlink():
        return True
    if not path.is_dir():
        return False
    if (path / _INSTALL_MARKER_FILE).is_file():
        return True
    meta = _cli_attr("_read_plugin_meta", _read_plugin_meta)(path)
    if isinstance(meta, dict):
        name = meta.get("name")
        if isinstance(name, str) and name.strip().lower() == "fractalpus":
            return True
    return False


def _is_win_sharing_error(exc: BaseException) -> bool:
    """Return True if *exc* represents a Windows file-lock/sharing/permission/non-empty-dir error."""
    if getattr(exc, "winerror", None) in (5, 32, 33, 145):
        return True
    return isinstance(exc, PermissionError)


def _rename_with_win_retry(
    src: Path,
    dst: Path,
    *,
    replace: bool = False,
    retries: int = 4,
    base_delay: float = 0.025,
) -> None:
    """Rename or replace with bounded backoff retry on Windows WinError 5/32/33."""
    op = os.replace if replace else os.rename
    max_attempts = max(1, int(retries))
    for attempt in range(max_attempts):
        try:
            op(src, dst)
            return
        except OSError as exc:
            if not _is_win_sharing_error(exc) or attempt + 1 >= max_attempts:
                raise
            time.sleep(min(0.25, base_delay * (2**attempt)))


def _resolve_python_executable(python_exe: str | None = None) -> str:
    """Resolve an absolute Python executable path without mangling Windows paths."""
    raw = str(python_exe if python_exe is not None else sys.executable).strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'"):
        raw = raw[1:-1].strip()
    if not raw:
        raw = sys.executable
    if not os.path.isabs(raw):
        found = shutil.which(raw)
        raw = found if found else os.path.abspath(raw)
    return raw


def stamp_hooks_manifests_in_root(
    target_root: Path | str,
    *,
    python_exe: str | None = None,
    require_antigravity_hooks: bool = False,
) -> dict[str, Any]:
    """Stamp BOTH Antigravity ``hooks.json`` and ``.codex/hooks.json`` with absolute Python."""
    from fractalpus.local_self_upgrade import stamp_installed_hooks_json_python

    root = Path(target_root)
    resolved_exe = _resolve_python_executable(python_exe)
    manifests: list[tuple[str, Path, bool]] = [
        ("antigravity", root / "hooks.json", require_antigravity_hooks),
        ("codex", root / ".codex" / "hooks.json", False),
    ]
    results: dict[str, Any] = {}
    errors: list[str] = []
    stamped_total = 0

    for label, path, required in manifests:
        if not path.is_file():
            if required:
                err = f"missing required {label} hooks manifest: {path}"
                results[label] = {"ok": False, "path": str(path), "error": err}
                errors.append(err)
            continue
        res = stamp_installed_hooks_json_python(path, python_exe=resolved_exe)
        results[label] = res
        if not res.get("ok"):
            errors.append(
                f"failed to stamp absolute Python in {label} {path.name}: {res.get('error')}"
            )
        else:
            stamped_total += int(res.get("stamped_count", 0))
            if label == "antigravity":
                try:
                    from fractalpus.native_cutover.hooks_rewriter import (
                        maybe_auto_cutover_hooks_json,
                    )

                    meta = _cli_attr("_read_plugin_meta", _read_plugin_meta)(root)
                    expected_ver = (
                        str(meta.get("version")).strip()
                        if isinstance(meta, dict) and meta.get("version")
                        else None
                    )
                    cutover = maybe_auto_cutover_hooks_json(
                        path,
                        expected_version=expected_ver,
                        python_exe=resolved_exe,
                    )
                    res["native_cutover"] = cutover.to_dict()
                except (ImportError, OSError, ValueError, RuntimeError) as exc:
                    res["native_cutover"] = {
                        "ok": False,
                        "mode": "python_stamp",
                        "reason": f"auto_cutover_error:{type(exc).__name__}",
                    }

    return {
        "ok": not errors,
        "python_exe": resolved_exe,
        "stamped_count": stamped_total,
        "manifests": results,
        "error": "; ".join(errors) if errors else "",
    }


def _clear_readonly_and_retry(func: Any, path: str, exc: BaseException) -> None:
    """shutil.rmtree error handler that clears read-only attributes and retries."""
    if not isinstance(exc, PermissionError):
        raise exc
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        raise exc
    func(path)


def _rmtree_safe(path: Path) -> None:
    """Remove a directory tree, handling read-only files on Windows (Python 3.10+)."""
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_readonly_and_retry)
    else:
        def _onerror(func: Any, target: str, exc_info: tuple[Any, BaseException, Any]) -> None:
            _clear_readonly_and_retry(func, target, exc_info[1])

        shutil.rmtree(path, onerror=_onerror)


def _remove_install_target(dst: Path) -> None:
    """Safely remove an existing Fractalpus-managed install target without traversing links."""
    if not _is_managed_install_target(dst):
        raise PermissionError(
            f"Refusing to remove unmanaged target (not a symlink/junction, missing valid "
            f"plugin.json with name='fractalpus', and missing {_INSTALL_MARKER_FILE}): {dst}"
        )
    if _is_junction(dst):
        os.rmdir(dst)
    elif dst.is_symlink() or dst.is_file():
        dst.unlink()
    else:
        from fractalpus.commands.cli_cells._plugin_detect import _win_retry_os_op

        _cli_attr("_win_retry_os_op", _win_retry_os_op)(_rmtree_safe, dst)


def _path_touches_ops_dir(path: Path) -> bool:
    """Return True if *path* is ``.ops`` or lies anywhere inside a ``.ops`` directory."""
    candidates: list[Path] = [path]
    try:
        candidates.append(_absolute_no_follow(path))
    except OSError:
        pass
    try:
        candidates.append(path.resolve())
    except OSError:
        pass
    for candidate in candidates:
        if any(part.casefold() == ".ops" for part in candidate.parts):
            return True
    return False


def _create_junction(src: Path, dst: Path) -> None:
    """Create a native Windows NTFS directory junction pointing dst -> src."""
    if _path_touches_ops_dir(src) or _path_touches_ops_dir(dst):
        raise ValueError(
            f"Refusing to create NTFS junction involving '.ops' ({dst!r} -> {src!r}): "
            "NTFS junctions/symlinks into '.ops' or its subdirectories cause catastrophic "
            "Windows data loss on 'git worktree remove'. Use FRACTALPUS_OPS_DIR / "
            "resolve_smartscript_store_hierarchy() read-only resolution or an isolated copy instead."
        )
    if os.name != "nt":
        raise OSError("NTFS directory junctions are only supported on Windows")
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(dst), str(src)],
        capture_output=True,
        text=True,
        check=False,
        **headless_subprocess_kwargs(),
    )
    if proc.returncode != 0 or not _is_junction(dst):
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise OSError(f"mklink /J failed: {detail}")


def _fsync_dir_best_effort(directory: Path) -> None:
    """Best-effort directory fsync for POSIX filesystems; no-op where unsupported."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(str(directory), flags)
    except (OSError, AttributeError):
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _atomic_write_bytes_durable(dst: Path, data: bytes) -> None:
    """Atomically write *data* to *dst* via sibling temp file + flush + os.fsync + os.replace."""
    dst_path = Path(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dst_path.parent),
            prefix=f".{dst_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, dst_path)
        tmp_path = None
        _fsync_dir_best_effort(dst_path.parent)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _atomic_copy_file_durable(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    follow_symlinks: bool = True,
) -> str:
    """Crash-resilient copy_function: sibling temp + flush + os.fsync + copystat + os.replace."""
    src_path = Path(src)
    dst_path = Path(dst)
    if dst_path.is_dir():
        dst_path = dst_path / src_path.name
    dst_path.parent.mkdir(parents=True, exist_ok=True)

    if not follow_symlinks and os.path.islink(src_path):
        link_target = os.readlink(src_path)
        tmp_link = dst_path.parent / f".{dst_path.name}.{os.getpid()}-{os.urandom(4).hex()}.tmp"
        try:
            os.symlink(link_target, tmp_link)
            os.replace(tmp_link, dst_path)
        except BaseException:
            try:
                tmp_link.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return str(dst_path)

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dst_path.parent),
            prefix=f".{dst_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            with open(src_path, "rb") as src_file:
                shutil.copyfileobj(src_file, tmp_file, length=1024 * 1024)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        try:
            shutil.copystat(src_path, tmp_path, follow_symlinks=follow_symlinks)
        except OSError:
            pass
        try:
            _rename_with_win_retry(tmp_path, dst_path, replace=True)
        except OSError as exc:
            if (
                _is_win_sharing_error(exc)
                and dst_path.is_file()
                and hashlib.sha256(src_path.read_bytes()).digest()
                == hashlib.sha256(dst_path.read_bytes()).digest()
            ):
                tmp_path.unlink(missing_ok=True)
                tmp_path = None
                return str(dst_path)
            raise
        tmp_path = None
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    return str(dst_path)


def _validate_staged_plugin_manifest(staged_dir: Path, src_resolved: Path) -> tuple[bool, str]:
    """Fail-closed validation that staged plugin.json is non-empty, NUL-free, and valid JSON."""
    manifest_path = staged_dir / "plugin.json"
    if not manifest_path.is_file():
        return False, f"staged copy missing plugin.json: {src_resolved}"
    try:
        raw = manifest_path.read_bytes()
    except OSError as exc:
        return False, f"failed to read staged plugin.json: {exc}"
    if not raw or not raw.strip():
        return False, f"staged plugin.json is empty: {manifest_path}"
    if b"\x00" in raw:
        return False, f"staged plugin.json contains NUL bytes: {manifest_path}"
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, f"staged plugin.json is invalid JSON: {exc}"
    if not isinstance(parsed, dict):
        return False, f"staged plugin.json must be a JSON object: {manifest_path}"
    return True, ""


def _prompt_with_default(label: str, default: str = "") -> str:
    """Prompt interactively via input(), falling back cleanly on blank input or EOF."""
    prompt = f"{label} [{default}]: " if default else f"{label}: "
    try:
        answer = input(prompt)
    except (EOFError, KeyboardInterrupt):
        return default
    cleaned = answer.strip()
    return cleaned if cleaned else default


def _install_plugin_target(
    src: Path,
    dst: Path,
    mode: str,
    *,
    force: bool = False,
) -> tuple[bool, str, str]:
    """Install *src* into *dst* using *mode*. Returns `(ok, actual_mode, message)`."""
    src_resolved = src.resolve()
    dst_abs = _absolute_no_follow(dst)
    dst_is_link = _is_junction(dst_abs) or dst_abs.is_symlink()
    dst_exists = dst_abs.exists() or dst_is_link

    # P0-2: Reject equal or overlapping source/destination in BOTH directions before any mutation.
    # For a symlink/junction dst, compare its unfollowed location so replacing a live link
    # pointing at src with --mode copy remains allowed (P1-A2).
    src_norm = _norm_abs_path(src_resolved)
    dst_cmp_norm = _norm_no_follow(dst_abs) if dst_is_link else _norm_abs_path(dst_abs)
    if dst_cmp_norm == src_norm:
        return False, "error", f"target path cannot be the plugin source root itself: {dst_abs}"
    if _is_same_or_within_norm(dst_cmp_norm, src_norm):
        return False, "error", f"target path cannot be inside plugin source root ({src_resolved}): {dst_abs}"
    if _is_same_or_within_norm(src_norm, dst_cmp_norm):
        return False, "error", f"plugin source root ({src_resolved}) cannot be inside target path: {dst_abs}"

    # P0-1: Guard against overwriting/deleting unmanaged directories before touching anything.
    if dst_exists:
        if not force:
            return False, "error", f"target already exists: {dst_abs} (use --force to replace)"
        if not _is_managed_install_target(dst_abs):
            return (
                False,
                "error",
                (
                    f"refusing to remove unmanaged target (not a symlink/junction, missing valid "
                    f"plugin.json with name='fractalpus', and missing {_INSTALL_MARKER_FILE}): {dst_abs}"
                ),
            )

    dst_abs.parent.mkdir(parents=True, exist_ok=True)
    if dst_abs.name.lower() == "fractalpus":
        from fractalpus.plugin_recovery import evict_shadow_plugin_dirs

        evict_shadow_plugin_dirs(dst_abs.parent)

    def _stamp_hooks_if_present(target_root: Path) -> tuple[bool, str]:
        target_hooks_json = target_root / "hooks.json"
        target_codex_hooks_json = target_root / ".codex" / "hooks.json"
        need_antigravity = (src_resolved / "hooks.json").is_file() or target_hooks_json.is_file()
        if not (need_antigravity or target_codex_hooks_json.is_file()):
            return True, ""
        stamp_summary = stamp_hooks_manifests_in_root(
            target_root,
            python_exe=sys.executable,
            require_antigravity_hooks=need_antigravity,
        )
        if not stamp_summary.get("ok"):
            return (
                False,
                str(stamp_summary.get("error") or "failed to stamp hooks manifests"),
            )
        return True, ""

    chosen = mode
    if chosen in ("link", "symlink"):
        if dst_exists:
            _remove_install_target(dst_abs)
            dst_exists = False
            dst_is_link = False
        try:
            os.symlink(str(src_resolved), str(dst_abs), target_is_directory=True)
            stamp_ok, stamp_err = _stamp_hooks_if_present(dst_abs)
            if not stamp_ok:
                return False, "error", stamp_err
            return True, "symlink", f"symlinked {dst_abs} -> {src_resolved}"
        except OSError as exc:
            if os.name == "nt":
                try:
                    _create_junction(src_resolved, dst_abs)
                    stamp_ok, stamp_err = _stamp_hooks_if_present(dst_abs)
                    if not stamp_ok:
                        return False, "error", stamp_err
                    return True, "junction", f"junctioned {dst_abs} -> {src_resolved}"
                except OSError as j_exc:
                    print(
                        f"warn: symlink failed ({exc}) and junction failed ({j_exc}); falling back to copy",
                        file=sys.stderr,
                    )
            else:
                print(f"warn: symlink failed ({exc}); falling back to copy", file=sys.stderr)
            chosen = "copy"
    elif chosen == "junction":
        if dst_exists:
            _remove_install_target(dst_abs)
            dst_exists = False
            dst_is_link = False
        if os.name == "nt":
            try:
                _create_junction(src_resolved, dst_abs)
                stamp_ok, stamp_err = _stamp_hooks_if_present(dst_abs)
                if not stamp_ok:
                    return False, "error", stamp_err
                return True, "junction", f"junctioned {dst_abs} -> {src_resolved}"
            except OSError as exc:
                return False, "error", f"failed to create NTFS junction ({exc})"
        try:
            os.symlink(str(src_resolved), str(dst_abs), target_is_directory=True)
            stamp_ok, stamp_err = _stamp_hooks_if_present(dst_abs)
            if not stamp_ok:
                return False, "error", stamp_err
            return True, "symlink", f"symlinked {dst_abs} -> {src_resolved} (POSIX fallback for --mode junction)"
        except OSError as exc:
            return False, "error", f"failed to create symlink fallback for junction ({exc})"

    # P1-A1 + #2204: Durable atomic sibling staging & swap for copy mode (with Windows sharing-error fallback).
    # Stage and back up OUTSIDE plugins_dir (in sibling .fractalpus-plugin-state/) so Antigravity never scans them.
    from fractalpus.plugin_recovery import plugin_state_dir

    state_dir = plugin_state_dir(dst_abs.parent)
    state_dir.mkdir(parents=True, exist_ok=True)
    staged_dir = Path(
        tempfile.mkdtemp(prefix=f"staging-{dst_abs.name}-", dir=str(state_dir))
    )
    backup_dir: Path | None = None
    try:
        # Stage with multi-threaded robocopy (/E /XJ /MT:16) on Windows or fast
        # copy2 on POSIX / when robocopy is unavailable.
        _stage_copy_tree(src_resolved, staged_dir)
        manifest_ok, manifest_err = _validate_staged_plugin_manifest(staged_dir, src_resolved)
        if not manifest_ok:
            return False, "error", manifest_err
        stamp_ok, stamp_err = _stamp_hooks_if_present(staged_dir)
        if not stamp_ok:
            return False, "error", stamp_err
        _fsync_dir_best_effort(staged_dir)

        if not dst_exists:
            try:
                _rename_with_win_retry(staged_dir, dst_abs, replace=True)
            except OSError as exc:
                if _is_win_sharing_error(exc):
                    shutil.copytree(
                        staged_dir,
                        dst_abs,
                        dirs_exist_ok=True,
                        copy_function=_atomic_copy_file_durable,
                    )
                    _sweep_stale_tilde_best_effort(dst_abs)
                    _fsync_dir_best_effort(dst_abs)
                    _fsync_dir_best_effort(dst_abs.parent)
                    return (
                        True,
                        "copy",
                        f"copied {src_resolved} -> {dst_abs} (in-place fallback after lock: {exc})",
                    )
                raise
            _sweep_stale_tilde_best_effort(dst_abs)
            _fsync_dir_best_effort(dst_abs.parent)
            return True, "copy", f"copied {src_resolved} -> {dst_abs}"

        if dst_is_link:
            _remove_install_target(dst_abs)
            _rename_with_win_retry(staged_dir, dst_abs, replace=True)
            _sweep_stale_tilde_best_effort(dst_abs)
            _fsync_dir_best_effort(dst_abs.parent)
            return True, "copy", f"copied {src_resolved} -> {dst_abs}"

        backup_dir = state_dir / f"backup-{dst_abs.name}-{os.getpid()}-{os.urandom(4).hex()}"
        try:
            _rename_with_win_retry(dst_abs, backup_dir)
        except OSError as exc:
            if _is_win_sharing_error(exc):
                shutil.copytree(
                    staged_dir,
                    dst_abs,
                    dirs_exist_ok=True,
                    copy_function=_atomic_copy_file_durable,
                )
                _sweep_stale_tilde_best_effort(dst_abs)
                _fsync_dir_best_effort(dst_abs)
                _fsync_dir_best_effort(dst_abs.parent)
                return (
                    True,
                    "copy",
                    f"copied {src_resolved} -> {dst_abs} (in-place fallback after lock: {exc})",
                )
            backup_dir = None
            raise

        try:
            _rename_with_win_retry(staged_dir, dst_abs)
        except OSError as swap_exc:
            # Roll back backup -> dst_abs if activating staged copy fails.
            rollback_err: OSError | None = None
            try:
                _rename_with_win_retry(backup_dir, dst_abs)
                backup_dir = None
            except OSError as rb_exc:
                rollback_err = rb_exc
            if _is_win_sharing_error(swap_exc) and rollback_err is None:
                shutil.copytree(
                    staged_dir,
                    dst_abs,
                    dirs_exist_ok=True,
                    copy_function=_atomic_copy_file_durable,
                )
                _sweep_stale_tilde_best_effort(dst_abs)
                _fsync_dir_best_effort(dst_abs)
                _fsync_dir_best_effort(dst_abs.parent)
                return (
                    True,
                    "copy",
                    f"copied {src_resolved} -> {dst_abs} (in-place fallback after lock: {swap_exc})",
                )
            if rollback_err is not None:
                return (
                    False,
                    "error",
                    f"failed to activate staged copy at {dst_abs} ({swap_exc}) and rollback failed ({rollback_err})",
                )
            return False, "error", f"failed to activate staged copy at {dst_abs} (rolled back): {swap_exc}"

        _sweep_stale_tilde_best_effort(dst_abs)
        _fsync_dir_best_effort(dst_abs.parent)

        # Swap succeeded; clean up backup directory (rename aside on WinError 5/32/33/145).
        try:
            _rmtree_safe(backup_dir)
        except OSError as rm_exc:
            if _is_win_sharing_error(rm_exc):
                deferred = backup_dir.with_name(
                    f"{backup_dir.name}.old.{os.getpid()}.{os.urandom(4).hex()}"
                )
                try:
                    _rename_with_win_retry(backup_dir, deferred)
                    print(
                        f"warn: replaced {dst_abs}; renamed locked backup to {deferred} for deferred GC ({rm_exc})",
                        file=sys.stderr,
                    )
                except OSError:
                    print(
                        f"warn: replaced {dst_abs} but could not remove old backup {backup_dir} ({rm_exc})",
                        file=sys.stderr,
                    )
            else:
                raise
        finally:
            backup_dir = None
        return True, "copy", f"copied {src_resolved} -> {dst_abs}"
    finally:
        if staged_dir.exists():
            try:
                _rmtree_safe(staged_dir)
            except OSError:
                pass


def _sweep_stale_tilde_best_effort(dst_abs: Path) -> None:
    """Best-effort sweep of stale ``~*`` temp dirs after copy/fallback installs."""
    try:
        from fractalpus.upgrade_cells.dirty_install_healer import (
            sweep_stale_tilde_temp_dirs,
        )

        sweep_stale_tilde_temp_dirs(dst_abs)
    except OSError:
        pass


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "_default_plugins_parent_dir",
    "_default_plugins_dir",
    "_absolute_no_follow",
    "_is_junction",
    "_strip_win_extended_prefix",
    "_read_link_target",
    "_detect_install_mode",
    "_same_path",
    "_INSTALL_MARKER_FILE",
    "_COPY_EXCLUDED_DIR_NAMES",
    "_COPY_EXCLUDED_FILE_PATTERNS",
    "_COPY_IGNORE_PATTERNS",
    "_robocopy_stage_dir",
    "_stage_copy_tree",
    "_norm_abs_path",
    "_norm_no_follow",
    "_is_same_or_within_norm",
    "_is_managed_install_target",
    "_is_win_sharing_error",
    "_rename_with_win_retry",
    "_resolve_python_executable",
    "stamp_hooks_manifests_in_root",
    "_clear_readonly_and_retry",
    "_rmtree_safe",
    "_remove_install_target",
    "_create_junction",
    "_fsync_dir_best_effort",
    "_atomic_write_bytes_durable",
    "_atomic_copy_file_durable",
    "_validate_staged_plugin_manifest",
    "_prompt_with_default",
    "_install_plugin_target",
)
