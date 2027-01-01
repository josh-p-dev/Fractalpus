"""Cross-process file locking, atomic I/O, path/glob guards, and receipt helpers."""
from __future__ import annotations

# ruff: noqa: F401
import fnmatch
import hashlib
import json
import os
import pathlib
import random
import re
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from fractalpus.fs_atomic import atomic_replace_with_retry, is_transient_fs_error

from fractalpus.graveyard_cells._constants import (
    BLACKBOARD_TYPED_SCHEMAS,
    DEFAULT_FRICTION_CANDIDATES_RELPATH,
    DEFAULT_GH_LIMIT,
    DEFAULT_GH_TIMEOUT_S,
    DEFAULT_GRAVEYARD_RELPATH,
    DEFAULT_MAX_ACTIVE_SCARS,
    DEFAULT_MAX_CHARS,
    DEFAULT_MAX_INJECTED_CHARS,
    DEFAULT_MAX_INJECTED_SCARS,
    DEFAULT_MAX_ITEMS,
    DEFAULT_MAX_MATCHES,
    DEFAULT_RSI_EVENTS_RELPATH,
    GRAVEYARD_INDEX_RELPATH,
    GRAVEYARD_INDEX_SCHEMA_VERSION,
    GRAVEYARD_JSONL_RELPATH,
    GRAVEYARD_SCHEMA_VERSION,
    GhRunner,
    LEGACY_BLACKBOARD_KINDS,
    MAX_ANTIBODY_ADVICE_CHARS,
    SEVERITY_WEIGHTS,
    TREG_MAX_OVERRIDE_RATIO,
    TREG_MIN_FIRINGS,
    TYPED_BLACKBOARD_KINDS,
    VALID_ANTIBODY_STATES,
    VALID_BLACKBOARD_KINDS,
    VALID_BLACKBOARD_STATUSES,
    VALID_GRAVEYARD_EVENTS,
    VALID_GRAVEYARD_SOURCES,
    VALID_GRAVEYARD_TRUST_TIERS,
    VALID_SEVERITIES,
    _BLACKBOARD_LAST_NS,
    _BLACKBOARD_SEQ,
    _BLACKBOARD_SEQ_LOCK,
    _DIGITS_4PLUS_RE,
    _GRAVEYARD_APPEND_LOCK,
    _HEX_PREFIX_RE,
    _LINE_COLON_RE,
    _LINE_WORD_RE,
    _LONG_HEX_RE,
    _RECEIPT_CMD_FAIL_RE,
    _RECEIPT_EXIT_RE,
    _RECEIPT_JSON_KEY_HINTS,
    _SHA256_HEX_RE,
    _THIS_DIR,
    _TOKEN_SPLIT_RE,
    _TOKEN_STOPWORDS,
    _fcntl,
    _import_sibling_loader,
    _load_sibling_module,
    _msvcrt,
    config_loader,
    get_facade_module,
)


# ---------------------------------------------------------------------------
# Shared Stdlib Utilities (no dependency on org_bus.py)
# ---------------------------------------------------------------------------

def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _non_empty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(val: Any) -> datetime | None:
    if not _is_nonempty_str(val):
        return None
    try:
        dt = datetime.fromisoformat(str(val).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _collapse_ws(text: str) -> str:
    return " ".join(str(text or "").split())


def _truncate_text(text: str, max_len: int) -> str:
    cleaned = _collapse_ws(text)
    if max_len <= 0:
        return ""
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 3:
        return cleaned[:max_len]
    return cleaned[: max_len - 3].rstrip() + "..."


def _atomic_write_bytes(path: pathlib.Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        atomic_replace_with_retry(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    _atomic_write_bytes(path, content.encode("utf-8"))


def _atomic_write_json(path: pathlib.Path, obj: Any, *, indent: int = 2) -> None:
    payload = json.dumps(obj, indent=indent) + "\n" if indent else json.dumps(obj, separators=(",", ":")) + "\n"
    _atomic_write_text(path, payload)


def _pid_is_alive(pid: int) -> bool | None:
    """Best-effort PID liveness check; returns None when unavailable/ambiguous."""
    if pid <= 0:
        return None
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False if kernel32.GetLastError() == 87 else None
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return None
                return exit_code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def _read_lock_holder_pid(lock_path: pathlib.Path) -> int | None:
    """Parse a leading numeric PID from a lockfile, if present."""
    try:
        raw = lock_path.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return None
    if not raw:
        return None
    token = raw.split()[0]
    if token.isdigit():
        return int(token)
    return None


@contextmanager
def acquire_fallback_file_lock(
    lock_path: pathlib.Path,
    timeout_s: float = 5.0,
    *,
    base_delay_s: float = 0.005,
    max_delay_s: float = 0.25,
) -> Iterator[None]:
    """Exclusive O_CREAT|O_EXCL file lock with mtime and dead-PID stale-lock recovery."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    deadline = start + max(0.05, float(timeout_s))
    stale_after_s = max(10.0, float(timeout_s) * 4.0)
    last_err: BaseException | None = None
    fd = -1
    created = False
    attempt = 0
    try:
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                os.write(fd, f"{os.getpid()} {time.time():.3f}\n".encode("utf-8"))
                os.close(fd)
                fd = -1
                created = True
                break
            except FileExistsError as exc:
                last_err = exc
                recovered = False
                try:
                    holder_pid = _read_lock_holder_pid(lock_path)
                    if holder_pid is not None and _pid_is_alive(holder_pid) is False:
                        lock_path.unlink(missing_ok=True)
                        recovered = True
                    else:
                        age = time.time() - lock_path.stat().st_mtime
                        if age > stale_after_s:
                            lock_path.unlink(missing_ok=True)
                            recovered = True
                except OSError:
                    pass
                if recovered:
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    waited_s = time.monotonic() - start
                    pid_label = holder_pid if (holder_pid := _read_lock_holder_pid(lock_path)) is not None else "unknown"
                    raise TimeoutError(
                        f"Timed out acquiring graveyard lock {lock_path} "
                        f"(holder_pid={pid_label}, waited_s={waited_s:.3f}, "
                        f"last_error={last_err!r})"
                    ) from exc
                exp_delay = min(float(max_delay_s), float(base_delay_s) * (2 ** min(attempt, 8)))
                jitter = random.uniform(0.0, exp_delay * 0.5)
                time.sleep(min(exp_delay + jitter, max(0.0, remaining)))
                attempt += 1
        yield
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if created:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


@contextmanager
def _graveyard_file_lock(
    lock_path: pathlib.Path,
    timeout_s: float = 5.0,
    *,
    base_delay_s: float = 0.005,
    max_delay_s: float = 0.25,
) -> Iterator[None]:
    """Cross-process exclusive lock using msvcrt/fcntl with O_CREAT|O_EXCL stale-lock fallback."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    deadline = start + max(0.05, float(timeout_s))
    last_err: BaseException | None = None

    def _timeout_error(exc: BaseException | None) -> TimeoutError:
        waited_s = time.monotonic() - start
        holder_pid = _read_lock_holder_pid(lock_path)
        pid_label = holder_pid if holder_pid is not None else "unknown"
        return TimeoutError(
            f"Timed out acquiring graveyard lock {lock_path} "
            f"(holder_pid={pid_label}, waited_s={waited_s:.3f}, "
            f"last_error={exc!r})"
        )

    def _sleep_backoff(attempt: int, remaining: float) -> None:
        exp_delay = min(float(max_delay_s), float(base_delay_s) * (2 ** min(attempt, 8)))
        jitter = random.uniform(0.0, exp_delay * 0.5)
        time.sleep(min(exp_delay + jitter, max(0.0, remaining)))

    if _msvcrt is not None or _fcntl is not None:
        fd = -1
        acquired = False
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
            attempt = 0
            if _msvcrt is not None:
                if os.fstat(fd).st_size == 0:
                    try:
                        os.write(fd, b"0")
                    except OSError:
                        pass
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
                        acquired = True
                        break
                    except OSError as exc:
                        last_err = exc
                        if not is_transient_fs_error(exc):
                            raise
                        remaining = deadline - time.monotonic()
                        if remaining <= 0.0:
                            raise _timeout_error(last_err) from exc
                        _sleep_backoff(attempt, remaining)
                        attempt += 1
            else:
                while True:
                    try:
                        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                        acquired = True
                        break
                    except (OSError, BlockingIOError) as exc:
                        last_err = exc
                        if not is_transient_fs_error(exc):
                            raise
                        remaining = deadline - time.monotonic()
                        if remaining <= 0.0:
                            raise _timeout_error(last_err) from exc
                        _sleep_backoff(attempt, remaining)
                        attempt += 1
            yield
            return
        finally:
            if acquired and fd >= 0:
                try:
                    if _msvcrt is not None:
                        os.lseek(fd, 0, os.SEEK_SET)
                        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
                    elif _fcntl is not None:
                        _fcntl.flock(fd, _fcntl.LOCK_UN)
                except OSError:
                    pass
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    with acquire_fallback_file_lock(
        lock_path,
        timeout_s=timeout_s,
        base_delay_s=base_delay_s,
        max_delay_s=max_delay_s,
    ):
        yield


def _graveyard_lock_path(gy_path: pathlib.Path) -> pathlib.Path:
    return gy_path.parent / f".{gy_path.name}.lock"


def _append_jsonl_line_unlocked(path: pathlib.Path, obj: dict[str, Any]) -> None:
    """Append a single UTF-8 JSON line without acquiring cross-process file lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line_bytes = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    for attempt in range(5):
        fd = -1
        try:
            fd = os.open(str(path), flags, 0o644)
            view = memoryview(line_bytes)
            written = 0
            while written < len(line_bytes):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError(f"Short write appending to {path}")
                written += n
            try:
                os.fsync(fd)
            except OSError:
                pass
            return
        except PermissionError:
            if attempt >= 4:
                raise
            time.sleep(0.02 * (attempt + 1))
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _append_jsonl_line(path: pathlib.Path, obj: dict[str, Any]) -> None:
    """Append a single UTF-8 JSON line safely under thread + cross-process lock."""
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(path)):
            _append_jsonl_line_unlocked(path, obj)


def _sanitize_scope_segment(scope: str, *, label: str = "scope") -> str:
    cleaned = str(scope or "").strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or not re.fullmatch(r"[A-Za-z0-9._-]+", cleaned)
    ):
        raise ValueError(
            f"Invalid {label} {scope!r}: must match [A-Za-z0-9._-]+ with no path separators or '..'."
        )
    return cleaned


def _strip_win_extended_prefix(path_str: str) -> str:
    if path_str.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path_str[len("\\\\?\\UNC\\"):]
    if path_str.startswith("\\\\?\\"):
        return path_str[len("\\\\?\\"):]
    return path_str


def _canonical_path(path: str | pathlib.Path) -> pathlib.Path:
    return pathlib.Path(_strip_win_extended_prefix(str(pathlib.Path(path).resolve())))


def _assert_within_dir(target: pathlib.Path, root: pathlib.Path, *, label: str = "path") -> pathlib.Path:
    resolved_root = _canonical_path(root)
    resolved_target = _canonical_path(target)
    if not resolved_target.is_relative_to(resolved_root):
        raise ValueError(
            f"Refusing {label} outside root boundary: {resolved_target} is not within {resolved_root}"
        )
    return resolved_target


def _normalize_glob_pattern(pattern: str, *, repo_root: str | pathlib.Path | None = None) -> str:
    """Convert backslashes to '/', strip leading './', collapse duplicate '/', reject traversal & external absolute paths."""
    raw = str(pattern or "").strip()
    if not raw:
        raise ValueError("owned_glob pattern cannot be empty.")
    posix = raw.replace("\\", "/")
    if posix.startswith("/") or re.match(r"^[a-zA-Z]:(/|$)", posix):
        if repo_root is not None:
            resolved_root = _canonical_path(repo_root)
            resolved_target = _canonical_path(raw)
            if resolved_target.is_relative_to(resolved_root):
                rel = resolved_target.relative_to(resolved_root).as_posix()
                if not rel or rel == ".":
                    raise ValueError(f"owned_glob {pattern!r} normalized to an empty path.")
                posix = rel
            else:
                raise ValueError(
                    f"owned_glob {pattern!r} must be relative (absolute path outside repo_root {resolved_root})."
                )
        else:
            raise ValueError(f"owned_glob {pattern!r} must be relative (absolute paths are not allowed).")
    parts: list[str] = []
    for seg in posix.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise ValueError(f"owned_glob {pattern!r} must not contain path traversal '..'.")
        parts.append(seg)
    if not parts:
        raise ValueError(f"owned_glob {pattern!r} normalized to an empty path.")
    return "/".join(parts)


def _is_glob_segment(seg: str) -> bool:
    return any(ch in seg for ch in "*?[]")


def _literal_extension(seg: str) -> str | None:
    if "." not in seg:
        return None
    ext = seg.rsplit(".", 1)[1]
    if not ext or _is_glob_segment(ext):
        return None
    return ext


def _globs_may_overlap(pat_a: str, pat_b: str) -> bool:
    """Conservative case-insensitive POSIX glob/prefix overlap check (fail-closed when unsure)."""
    a = _normalize_glob_pattern(pat_a).lower()
    b = _normalize_glob_pattern(pat_b).lower()
    if a == b:
        return True
    if fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a):
        return True
    sa = a.split("/")
    sb = b.split("/")
    min_len = min(len(sa), len(sb))
    for i in range(min_len):
        pa, pb = sa[i], sb[i]
        if pa == "**" or pb == "**":
            return True
        ga, gb = _is_glob_segment(pa), _is_glob_segment(pb)
        if not ga and not gb:
            if pa != pb:
                return False
        elif ga and not gb:
            if not fnmatch.fnmatchcase(pb, pa):
                return False
        elif gb and not ga:
            if not fnmatch.fnmatchcase(pa, pb):
                return False
        else:
            if i == len(sa) - 1 and i == len(sb) - 1:
                ea, eb = _literal_extension(pa), _literal_extension(pb)
                if ea is not None and eb is not None and ea != eb:
                    return False
    return True


def _next_blackboard_stamp() -> tuple[int, int]:
    """Return a process-wide strictly increasing (epoch_ns, seq) pair."""
    global _BLACKBOARD_LAST_NS, _BLACKBOARD_SEQ
    now_ns = time.time_ns()
    facade = get_facade_module()
    with _BLACKBOARD_SEQ_LOCK:
        last_ns = getattr(facade, "_BLACKBOARD_LAST_NS", _BLACKBOARD_LAST_NS) if facade is not None else _BLACKBOARD_LAST_NS
        seq = getattr(facade, "_BLACKBOARD_SEQ", _BLACKBOARD_SEQ) if facade is not None else _BLACKBOARD_SEQ
        if now_ns <= last_ns:
            now_ns = last_ns
            seq += 1
        else:
            last_ns = now_ns
            seq = 0
        _BLACKBOARD_LAST_NS = last_ns
        _BLACKBOARD_SEQ = seq
        if facade is not None:
            facade._BLACKBOARD_LAST_NS = last_ns
            facade._BLACKBOARD_SEQ = seq
        return now_ns, seq


def _stamp_now() -> tuple[int, int, str, str]:
    created_ns, created_seq = _next_blackboard_stamp()
    now = datetime.fromtimestamp(created_ns // 1_000_000_000, tz=timezone.utc)
    return (
        created_ns,
        created_seq,
        now.strftime("%Y%m%dT%H%M%SZ"),
        now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def _is_valid_sha256_digest(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return bool(_SHA256_HEX_RE.match(value.strip()))


def _normalize_sha256_digest(value: str) -> str:
    if not _is_valid_sha256_digest(value):
        return ""
    raw = value.strip()
    if raw.lower().startswith("sha256:"):
        raw = raw[len("sha256:"):]
    return f"sha256:{raw.lower()}"


def _validate_falsifying_receipt_sha256(value: Any) -> tuple[bool, str]:
    if _is_valid_sha256_digest(value):
        return True, _normalize_sha256_digest(value)
    return (
        False,
        "Invalid falsifying_receipt_sha256: expected 64-hex SHA-256 digest (optional 'sha256:' prefix).",
    )


def _is_valid_receipt_value(val: str) -> bool:
    s = str(val or "").strip()
    if not s:
        return False
    if _SHA256_HEX_RE.match(s):
        return True
    if s.startswith("{"):
        try:
            parsed = json.loads(s)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            if any(
                any(hint in str(k).lower() for hint in _RECEIPT_JSON_KEY_HINTS)
                for k in parsed.keys()
            ):
                return True
    try:
        if len(s) < 1024 and pathlib.Path(s).is_file():
            return True
    except (OSError, ValueError):
        pass
    if _RECEIPT_EXIT_RE.search(s) or _RECEIPT_CMD_FAIL_RE.search(s):
        return True
    return False


def _iter_receipt_strings(rec: dict[str, Any]) -> list[str]:
    items: list[str] = []
    for k in ("falsifying_receipt", "falsified_by"):
        v = rec.get(k)
        if isinstance(v, str) and v.strip():
            items.append(v.strip())
        elif isinstance(v, list):
            for item in v:
                if isinstance(item, str) and item.strip():
                    items.append(item.strip())
    return items


def _is_verifiable_graveyard_receipt(rec: dict[str, Any]) -> tuple[bool, str]:
    if not isinstance(rec, dict):
        return False, "record is not a dict"
    if "falsifying_receipt_sha256" in rec and rec["falsifying_receipt_sha256"] is not None:
        ok, info = _validate_falsifying_receipt_sha256(rec["falsifying_receipt_sha256"])
        if not ok:
            return False, info
        return True, "falsifying_receipt_sha256"
    for item in _iter_receipt_strings(rec):
        if _is_valid_receipt_value(item):
            return True, "receipt_value"
    return False, "missing or unverifiable falsifying_receipt (NC-RSI-1)"


def _has_invalid_receipt_sha256(scar: dict[str, Any]) -> bool:
    if str(scar.get("trust_tier") or "").strip().lower() == "receipt_verified":
        if "falsifying_receipt_sha256" in scar and scar["falsifying_receipt_sha256"] is not None:
            if not _is_valid_sha256_digest(scar["falsifying_receipt_sha256"]):
                return True
            return False
        if not any(_is_valid_receipt_value(item) for item in _iter_receipt_strings(scar)):
            return True
    return False


def _has_graveyard_receipt(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    if _is_valid_sha256_digest(payload.get("falsifying_receipt_sha256")):
        return True
    for k in ("falsifying_receipt", "falsified_by"):
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            return True
        if isinstance(v, list) and any(isinstance(item, str) and item.strip() for item in v):
            return True
    return False


def _sha256_file(path: pathlib.Path) -> str:
    """Return hex SHA-256 digest of ``path``, or empty string if unreadable."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""
