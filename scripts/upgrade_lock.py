"""Cross-process lockfile and pip debris hygiene for ``fractalpus upgrade``."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import site
import socket
import sys
import tempfile
import time
import warnings
from collections.abc import Iterable, Iterator
from pathlib import Path


def _load_sibling_loader() -> object:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    import importlib.util as _importlib_util

    loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
    spec = _importlib_util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
    mod = _importlib_util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        _se_mod = _load_sibling_loader().try_load_sibling_module(  # type: ignore[attr-defined]
            "summary_emitter", base_dir=Path(__file__).resolve().parent
        )
        if _se_mod is not None:
            emit_summary = _se_mod.emit_summary
        else:
            def emit_summary(payload: object, stream: object = None) -> None:
                target = sys.stdout if stream is None else stream
                target.write(json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n")

DEFAULT_LOCK_FILENAME = "fractalpus-upgrade.lock"
DEFAULT_LOCK_TIMEOUT_SECONDS = 30.0
DEFAULT_LOCK_STALE_TTL_SECONDS = 600.0
DEFAULT_LOCK_POLL_INTERVAL_SECONDS = 0.25

_DEBRIS_RE = re.compile(r"^~+ractalpus-.*\.dist-info$", re.IGNORECASE)
_STALE_TMP_ARTIFACT_RE = re.compile(r".+\.tmp\..+")


class UpgradeLockError(RuntimeError):
    """Raised when the cross-process upgrade lock cannot be acquired."""


def default_upgrade_lock_path() -> Path:
    """Return the canonical cross-process upgrade lockfile path."""
    return Path(tempfile.gettempdir()) / DEFAULT_LOCK_FILENAME


def _is_pid_alive(pid: int) -> bool:
    """Best-effort cross-platform check whether a process ID is still running."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            process_query_limited_information = 0x1000
            handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    still_active = 259
                    return exit_code.value == still_active
                return True
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, AttributeError, ValueError, TypeError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_lock_metadata(lock_path: Path) -> dict[str, object]:
    """Read JSON metadata from an existing lockfile; return {} if unreadable."""
    try:
        raw = lock_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _is_lock_stale(
    lock_path: Path,
    metadata: dict[str, object],
    *,
    now: float,
    stale_ttl_seconds: float,
) -> tuple[bool, str]:
    """Return ``(is_stale, reason)`` for an existing lockfile."""
    pid_val = metadata.get("pid")
    started_val = metadata.get("started_at")

    if (
        isinstance(pid_val, int)
        and not isinstance(pid_val, bool)
        and pid_val != os.getpid()
        and not _is_pid_alive(pid_val)
    ):
        return True, f"holder pid {pid_val} is no longer running"

    if isinstance(started_val, (int, float)) and not isinstance(started_val, bool):
        age = now - float(started_val)
        if age >= stale_ttl_seconds:
            return True, f"lock age {age:.1f}s exceeded TTL {stale_ttl_seconds:.1f}s"
    else:
        try:
            mtime_age = now - lock_path.stat().st_mtime
            if mtime_age >= stale_ttl_seconds:
                return True, f"lock mtime age {mtime_age:.1f}s exceeded TTL {stale_ttl_seconds:.1f}s"
        except OSError:
            return True, "lockfile disappeared"

    return False, ""


@contextlib.contextmanager
def acquire_upgrade_lock(
    lock_path: Path | None = None,
    *,
    timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    stale_ttl_seconds: float = DEFAULT_LOCK_STALE_TTL_SECONDS,
    poll_interval_seconds: float = DEFAULT_LOCK_POLL_INTERVAL_SECONDS,
) -> Iterator[Path]:
    """Acquire an exclusive cross-process upgrade lockfile.

    Writes JSON metadata (``pid``, ``started_at``, ``hostname``) atomically via
    ``os.O_CREAT | os.O_EXCL``. Recovers stale locks whose holder PID is dead or
    whose age exceeds ``stale_ttl_seconds``. Raises ``UpgradeLockError`` if the
    lock remains contended past ``timeout_seconds``.
    """
    path = Path(lock_path) if lock_path is not None else default_upgrade_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    my_pid = os.getpid()
    acquired = False

    while True:
        now = time.time()
        payload = json.dumps(
            {
                "pid": my_pid,
                "started_at": now,
                "hostname": socket.gethostname(),
            }
        ).encode("utf-8")
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            metadata = _read_lock_metadata(path)
            stale, _reason = _is_lock_stale(
                path,
                metadata,
                now=now,
                stale_ttl_seconds=stale_ttl_seconds,
            )
            if stale:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
                continue

            if time.monotonic() >= deadline:
                holder_pid = metadata.get("pid", "unknown")
                started_val = metadata.get("started_at")
                age_str = (
                    f"{now - float(started_val):.1f}s"
                    if isinstance(started_val, (int, float)) and not isinstance(started_val, bool)
                    else "unknown"
                )
                raise UpgradeLockError(
                    f"Another fractalpus upgrade is in progress (lock: {path}, "
                    f"holder pid: {holder_pid}, age: {age_str}). "
                    f"Wait for it to finish, or remove {path} if the process exited unexpectedly."
                )
            time.sleep(max(0.01, float(poll_interval_seconds)))

    try:
        yield path
    finally:
        if acquired:
            try:
                current = _read_lock_metadata(path)
                if not current or current.get("pid") == my_pid:
                    path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass


def _default_site_packages_dirs() -> list[Path]:
    """Return candidate site-packages directories for the current interpreter."""
    dirs: list[Path] = []
    try:
        for entry in site.getsitepackages():
            dirs.append(Path(entry))
    except (AttributeError, OSError):
        dirs = []
    try:
        user_site = site.getusersitepackages()
        if user_site:
            dirs.append(Path(user_site))
    except (AttributeError, OSError):
        user_site = None
    # Deduplicate while preserving order.
    seen: set[str] = set()
    unique: list[Path] = []
    for d in dirs:
        key = str(d).lower() if sys.platform == "win32" else str(d)
        if key not in seen:
            seen.add(key)
            unique.append(d)
    return unique


def cleanup_pip_debris(site_packages_dirs: Iterable[Path] | None = None) -> list[str]:
    """Best-effort recursive removal of stale ``~*`` pip debris entries.

    Skips non-debris entries and never raises if an entry is locked by
    another live process. Returns the list of removed paths.
    """
    dirs = list(site_packages_dirs) if site_packages_dirs is not None else _default_site_packages_dirs()
    removed: list[str] = []
    for sp_dir in dirs:
        if not sp_dir.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(sp_dir, topdown=True, followlinks=False):
            current = Path(dirpath)
            keep_dirs: list[str] = []
            for dname in dirnames:
                if dname.startswith("~"):
                    entry = current / dname
                    try:
                        shutil.rmtree(entry, ignore_errors=False)
                        removed.append(str(entry))
                    except OSError as exc:
                        # Directory may still be locked by another live process; skip safely.
                        warnings.warn(
                            f"Skipped locked pip debris {entry}: {exc}",
                            RuntimeWarning,
                            stacklevel=2,
                        )
                else:
                    keep_dirs.append(dname)
            dirnames[:] = keep_dirs
            for fname in filenames:
                if fname.startswith("~"):
                    entry = current / fname
                    try:
                        entry.unlink()
                        removed.append(str(entry))
                    except OSError as exc:
                        # File may still be locked by another live process; skip safely.
                        warnings.warn(
                            f"Skipped locked pip debris {entry}: {exc}",
                            RuntimeWarning,
                            stacklevel=2,
                        )
    return removed


def _default_native_artifact_dirs() -> list[Path]:
    """Return safe default native binary directories when they exist."""
    candidate = Path.home() / ".config" / "fractalpus" / "bin"
    return [candidate] if candidate.is_dir() else []


def cleanup_stale_tmp_artifacts(
    directories: Iterable[Path] | None = None,
    *,
    min_age_seconds: float = 0.0,
) -> list[str]:
    """Best-effort removal of stale ``*.tmp.*`` native/temp artifact files.

    Leaves non-``*.tmp.*`` files and directories untouched, respects
    ``min_age_seconds`` when positive, and skips locked/in-use files with a
    ``RuntimeWarning`` instead of raising. Returns the list of removed paths.
    """
    dirs = list(directories) if directories is not None else _default_native_artifact_dirs()
    now = time.time()
    min_age = max(0.0, float(min_age_seconds))
    removed: list[str] = []
    for raw_dir in dirs:
        target_dir = Path(raw_dir)
        if not target_dir.is_dir():
            continue
        for entry in target_dir.iterdir():
            if not _STALE_TMP_ARTIFACT_RE.match(entry.name):
                continue
            try:
                if entry.is_dir():
                    continue
                if min_age > 0.0:
                    age = now - entry.stat().st_mtime
                    if age < min_age:
                        continue
                entry.unlink()
                removed.append(str(entry))
            except OSError as exc:
                warnings.warn(
                    f"Skipped locked temp artifact {entry}: {exc}",
                    RuntimeWarning,
                    stacklevel=2,
                )
    return removed


def inspect_upgrade_lock(
    lock_path: Path | None = None,
    *,
    stale_ttl_seconds: float = DEFAULT_LOCK_STALE_TTL_SECONDS,
    now: float | None = None,
) -> dict[str, object]:
    """Inspect cross-process fractalpus upgrade lockfile status without modifying it."""
    path = Path(lock_path) if lock_path is not None else default_upgrade_lock_path()
    if not path.exists():
        return {
            "lock_path": str(path),
            "locked": False,
            "stale": False,
            "reason": "",
            "pid": None,
            "hostname": None,
            "age_seconds": None,
        }

    now_val = time.time() if now is None else float(now)
    metadata = _read_lock_metadata(path)
    stale, reason = _is_lock_stale(
        path,
        metadata,
        now=now_val,
        stale_ttl_seconds=stale_ttl_seconds,
    )

    pid_val = metadata.get("pid")
    pid = pid_val if isinstance(pid_val, int) and not isinstance(pid_val, bool) else None
    hostname_val = metadata.get("hostname")
    hostname = hostname_val if isinstance(hostname_val, str) else None
    started_val = metadata.get("started_at")
    age_seconds = (
        round(max(0.0, now_val - float(started_val)), 1)
        if isinstance(started_val, (int, float)) and not isinstance(started_val, bool)
        else None
    )

    return {
        "lock_path": str(path),
        "locked": True,
        "stale": stale,
        "reason": reason,
        "pid": pid,
        "hostname": hostname,
        "age_seconds": age_seconds,
    }


def format_upgrade_lock_summary(status: dict[str, object]) -> str:
    """Format upgrade lock inspection status as a single-line key=value summary."""
    locked = bool(status.get("locked", False))
    stale = bool(status.get("stale", False))
    state = "unlocked" if not locked else ("stale" if stale else "locked")
    parts = [f"upgrade-lock state={state}", f"locked={locked}", f"stale={stale}"]
    if status.get("pid") is not None:
        parts.append(f"pid={status['pid']}")
    if status.get("age_seconds") is not None:
        parts.append(f"age_seconds={status['age_seconds']}")
    if status.get("hostname"):
        parts.append(f"hostname={status['hostname']}")
    if status.get("reason"):
        parts.append(f"reason={status['reason']}")
    parts.append(f"lock_path={status.get('lock_path', '')}")
    return " ".join(" ".join(parts).splitlines())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect cross-process fractalpus upgrade lockfile status."
    )
    parser.add_argument("--lock-path", default=None)
    parser.add_argument(
        "--stale-ttl-seconds",
        type=float,
        default=DEFAULT_LOCK_STALE_TTL_SECONDS,
    )
    parser.add_argument("--summary", action="store_true", default=False)
    args = parser.parse_args(argv)

    status = inspect_upgrade_lock(
        args.lock_path,
        stale_ttl_seconds=args.stale_ttl_seconds,
    )
    if args.summary:
        print(format_upgrade_lock_summary(status))
    else:
        emit_summary(status)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
