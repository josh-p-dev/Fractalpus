"""Cohesive blackboard & bi-temporal graveyard scar subsystem v2.0 for Fractalpus.

Zero-dependency Python stdlib module (imports only sibling `config_loader`, zero
circular imports from `org_bus.py`). Consolidates:

- Atomic `blackboard_post --supersedes` rollback (Astra P1-C4).
- Append-only event-sourced `.ops/graveyard.jsonl` (`schema_version: "2.0"`)
  with cross-process file locking (Windows `msvcrt.locking` / POSIX `fcntl.flock`
  + `O_CREAT | O_EXCL` stale-lock fallback), deterministic fingerprinting,
  bi-temporal expiry/supersession, Treg override decay, and fail-closed
  `NC-RSI-1` receipt verification.
- Atomic `<10ms` `.ops/graveyard_scars_index.json` compiler with `<200` active
  cap utility eviction and inverted lookup maps (`by_tool`, `by_glob_prefix`,
  `by_token`, `regex_candidates`).
- Cross-organ promoter consuming `.ops/runtime/friction_candidates.jsonl` and
  `.ops/rsi/events.jsonl` (`smartscript.deopt_bailout`).
- Lossless schema migration (`MIGRATORS["1.0->2.0"]`) and compaction.
- Consolidated read-only recall (`graveyard_recall` symbols) and prior-art
  consult (`prior_art_consult` symbols).
"""
from __future__ import annotations

import argparse
import ast
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fnmatch
import hashlib
import importlib.util
import json
import math
import os
import pathlib
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Iterator, Sequence
from xml.sax.saxutils import escape as xml_escape

try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - non-Windows
    _msvcrt = None  # type: ignore[assignment]

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

_THIS_DIR = pathlib.Path(__file__).resolve().parent


def _import_sibling_loader():
    try:
        from scripts._sibling_loader import load_sibling_module
        return load_sibling_module
    except ImportError:  # pragma: no cover - script-mode import fallback
        _spec = importlib.util.spec_from_file_location("_sibling_loader", _THIS_DIR / "_sibling_loader.py")
        if _spec is None or _spec.loader is None:
            raise ImportError(f"Cannot load sibling loader from {_THIS_DIR}")
        _mod = importlib.util.module_from_spec(_spec)
        sys.modules.setdefault("_sibling_loader", _mod)
        _spec.loader.exec_module(_mod)
        return _mod.load_sibling_module


_load_sibling_module = _import_sibling_loader()


config_loader = _load_sibling_module("config_loader")

# ---------------------------------------------------------------------------
# Constants & Schemas
# ---------------------------------------------------------------------------

VALID_GRAVEYARD_TRUST_TIERS: frozenset[str] = frozenset({"receipt_verified", "unverified_note"})
VALID_GRAVEYARD_SOURCES: frozenset[str] = frozenset({
    "tool_failure",
    "ci_failure",
    "astra_catch",
    "deopt_bailout",
    "manual",
})
VALID_ANTIBODY_STATES: frozenset[str] = frozenset({
    "candidate",
    "active",
    "hardened_by_test",
    "superseded",
    "expired",
})
VALID_SEVERITIES: frozenset[str] = frozenset({"P0", "P1", "P2"})
VALID_GRAVEYARD_EVENTS: frozenset[str] = frozenset({
    "scar",
    "hit",
    "prevented",
    "harden",
    "supersede",
    "quarantine",
    "expire",
})
SEVERITY_WEIGHTS: dict[str, float] = {"P0": 10.0, "P1": 5.0, "P2": 2.0}
MAX_ANTIBODY_ADVICE_CHARS = 200
TREG_MIN_FIRINGS = 10
TREG_MAX_OVERRIDE_RATIO = 0.15

TYPED_BLACKBOARD_KINDS = frozenset({"contract", "blocker", "discovery", "graveyard"})
LEGACY_BLACKBOARD_KINDS = frozenset({"unblock", "warning", "note"})
VALID_BLACKBOARD_KINDS = TYPED_BLACKBOARD_KINDS | LEGACY_BLACKBOARD_KINDS
VALID_BLACKBOARD_STATUSES = frozenset({"open", "resolved", "superseded", "active"})
BLACKBOARD_TYPED_SCHEMAS: dict[str, frozenset[str]] = {
    "contract": frozenset({"boundary", "interface", "owner", "frozen"}),
    "blocker": frozenset({"blocked_slot", "owner", "issue", "workaround"}),
    "discovery": frozenset({"evidence", "file_line", "confidence"}),
    "graveyard": frozenset({
        "hypothesis",
        "hypothesis_tested",
        "falsified_by",
        "falsifying_receipt",
        "boundary_conditions",
        "do_instead",
        "signature",
        "files_touched",
    }),
}

GRAVEYARD_JSONL_RELPATH = pathlib.Path(".ops") / "graveyard.jsonl"
DEFAULT_GRAVEYARD_RELPATH = GRAVEYARD_JSONL_RELPATH
GRAVEYARD_INDEX_RELPATH = pathlib.Path(".ops") / "graveyard_scars_index.json"
GRAVEYARD_SCHEMA_VERSION = "2.0"
GRAVEYARD_INDEX_SCHEMA_VERSION = "2.0"
DEFAULT_MAX_INJECTED_SCARS = 3
DEFAULT_MAX_INJECTED_CHARS = 800
DEFAULT_MAX_ACTIVE_SCARS = 200
DEFAULT_FRICTION_CANDIDATES_RELPATH = pathlib.Path(".ops") / "runtime" / "friction_candidates.jsonl"
DEFAULT_RSI_EVENTS_RELPATH = pathlib.Path(".ops") / "rsi" / "events.jsonl"

# Recall defaults
DEFAULT_MAX_ITEMS = 10
DEFAULT_MAX_CHARS = 2400

# Consult defaults
DEFAULT_GH_LIMIT = 50
DEFAULT_MAX_MATCHES = 20
DEFAULT_GH_TIMEOUT_S = 30
GhRunner = Callable[..., tuple[int, str, str]]

_BLACKBOARD_SEQ_LOCK = threading.Lock()
_BLACKBOARD_LAST_NS = 0
_BLACKBOARD_SEQ = 0
_GRAVEYARD_APPEND_LOCK = threading.Lock()

_HEX_PREFIX_RE = re.compile(r"0x[0-9a-fA-F]+")
_LONG_HEX_RE = re.compile(r"\b[0-9a-fA-F]{8,}\b")
_SHA256_HEX_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")
_RECEIPT_EXIT_RE = re.compile(r"\b(?:exit(?:[_\s-]?code)?|rc)\s*[=:]?\s*\d+\b", re.IGNORECASE)
_RECEIPT_CMD_FAIL_RE = re.compile(
    r"\b(?:pytest|unittest|cargo\s+test|go\s+test|npm\s+test)\b.*\b(?:fail(?:ed|ure)?|error|exit|rc)\b",
    re.IGNORECASE,
)
_RECEIPT_JSON_KEY_HINTS = ("receipt", "exit", "sha", "digest", "command", "cmd", "rc")
_LINE_COLON_RE = re.compile(r":\d+")
_LINE_WORD_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_DIGITS_4PLUS_RE = re.compile(r"\b\d{4,}\b")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9._-]+")
_TOKEN_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "not", "was", "are",
    "has", "have", "had", "but", "all", "any", "can", "use", "run", "when",
    "after", "before", "into", "over", "under", "via", "new", "old", "true",
    "false", "none", "null", "error", "failed", "failure",
})


# ---------------------------------------------------------------------------
# Shared Stdlib Utilities (no dependency on org_bus.py)
# ---------------------------------------------------------------------------

def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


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
        for attempt in range(5):
            try:
                os.replace(tmp, str(path))
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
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


@contextmanager
def _graveyard_file_lock(lock_path: pathlib.Path, timeout_s: float = 5.0) -> Iterator[None]:
    """Cross-process exclusive lock using msvcrt/fcntl with O_CREAT|O_EXCL stale-lock fallback."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    stale_after_s = max(10.0, float(timeout_s) * 4.0)

    if _msvcrt is not None or _fcntl is not None:
        fd = -1
        acquired = False
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
            if _msvcrt is not None:
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
                        acquired = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out acquiring graveyard lock: {lock_path}")
                        time.sleep(0.01)
            else:
                while True:
                    try:
                        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                        acquired = True
                        break
                    except (OSError, BlockingIOError):
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out acquiring graveyard lock: {lock_path}")
                        time.sleep(0.01)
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

    # Fallback: O_CREAT | O_EXCL with stale-lock recovery.
    fd = -1
    created = False
    try:
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                os.write(fd, f"{os.getpid()} {time.time():.3f}\n".encode("utf-8"))
                os.close(fd)
                fd = -1
                created = True
                break
            except FileExistsError:
                try:
                    age = time.time() - lock_path.stat().st_mtime
                    if age > stale_after_s:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring graveyard lock: {lock_path}")
                time.sleep(0.01)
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
    with _BLACKBOARD_SEQ_LOCK:
        if now_ns <= _BLACKBOARD_LAST_NS:
            now_ns = _BLACKBOARD_LAST_NS
            _BLACKBOARD_SEQ += 1
        else:
            _BLACKBOARD_LAST_NS = now_ns
            _BLACKBOARD_SEQ = 0
        return now_ns, _BLACKBOARD_SEQ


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


# ---------------------------------------------------------------------------
# Blackboard Validation, Public APIs & CLI Handlers
# ---------------------------------------------------------------------------

def _validate_blackboard_primitive(val: Any, *, label: str) -> Any:
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"Blackboard payload {label} must be a finite number.")
        return val
    if isinstance(val, str):
        if not val.strip():
            raise ValueError(f"Blackboard payload {label} must be a non-empty string.")
        return val
    raise ValueError(
        f"Blackboard payload {label} must be a non-empty string, finite number, or boolean (got {type(val).__name__})."
    )


def _validate_blackboard_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"Blackboard payload must be a JSON object dict (got {type(payload).__name__}).")
    cleaned: dict[str, Any] = {}
    for raw_k, raw_v in payload.items():
        if not _is_nonempty_str(raw_k):
            raise ValueError("Blackboard payload keys must be non-empty strings.")
        key = str(raw_k).strip()
        if isinstance(raw_v, list):
            if not raw_v:
                raise ValueError(f"Blackboard payload {key!r} list must not be empty.")
            cleaned[key] = [
                _validate_blackboard_primitive(item, label=f"{key}[{idx}]")
                for idx, item in enumerate(raw_v)
            ]
        else:
            cleaned[key] = _validate_blackboard_primitive(raw_v, label=repr(key))
    return cleaned


def resolve_blackboard_dir(
    *,
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> pathlib.Path:
    """Order: --blackboard-dir -> <ops_dir>/blackboard -> config ops_runtime_dir/blackboard -> resolve_ops_root(<cwd>)/blackboard."""
    if str(blackboard_dir or "").strip():
        return pathlib.Path(blackboard_dir).resolve()
    if str(ops_dir or "").strip():
        return pathlib.Path(ops_dir).resolve() / "blackboard"
    base_cwd = pathlib.Path(cwd).resolve() if cwd is not None else pathlib.Path.cwd().resolve()
    paths = config_loader.resolve_paths(base_cwd)
    runtime_dir = str(paths.get("ops_runtime_dir") or "").strip()
    if runtime_dir:
        return pathlib.Path(runtime_dir).resolve() / "blackboard"
    return config_loader.resolve_ops_root(base_cwd) / "blackboard"


def _blackboard_sort_key(data: dict[str, Any], filename: str) -> tuple[str, int, int, int, str]:
    raw_ns = data.get("created_ns")
    has_ns = isinstance(raw_ns, int) and not isinstance(raw_ns, bool)
    raw_seq = data.get("created_seq")
    has_seq = isinstance(raw_seq, int) and not isinstance(raw_seq, bool)
    return (
        str(data.get("created_utc") or ""),
        1 if has_ns else 0,
        raw_ns if has_ns else 0,
        raw_seq if has_seq else 0,
        filename,
    )


def _find_blackboard_entry_file(
    scope_dir: pathlib.Path,
    bb_dir: pathlib.Path,
    entry_id: str,
) -> tuple[pathlib.Path, dict[str, Any]] | None:
    target_id = str(entry_id or "").strip()
    if not target_id or not scope_dir.exists() or not scope_dir.is_dir():
        return None
    for fp in sorted(scope_dir.glob("*.json")):
        if fp.name.startswith("."):
            continue
        try:
            resolved_fp = _assert_within_dir(fp, bb_dir, label="blackboard entry")
            if not resolved_fp.is_file():
                continue
            data = json.loads(resolved_fp.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if isinstance(data, dict) and str(data.get("id") or "").strip() == target_id:
            return resolved_fp, data
    return None


def blackboard_supersede(
    *,
    scope: str,
    old_id: str,
    superseded_by: str,
    invalid_at: str = "",
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Close an existing blackboard entry in-place (bi-temporal: never delete)."""
    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope")
    clean_old = str(old_id or "").strip()
    clean_new = str(superseded_by or "").strip()
    if not clean_old:
        raise ValueError("Superseded entry id (`old_id`) must be a non-empty string.")
    if not clean_new:
        raise ValueError("`superseded_by` must be a non-empty entry id string.")
    if str(invalid_at or "").strip():
        if _parse_iso_utc(invalid_at) is None:
            raise ValueError(f"Invalid `invalid_at` timestamp: {invalid_at!r}")
        eff_invalid_at = str(invalid_at).strip()
    else:
        eff_invalid_at = _utc_now_iso()

    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    scope_dir = _assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")
    found = _find_blackboard_entry_file(scope_dir, bb_dir, clean_old)
    if found is None:
        raise ValueError(f"Blackboard entry {clean_old!r} not found in scope {safe_scope!r}.")
    fp, data = found
    data["invalid_at"] = eff_invalid_at
    data["superseded_by"] = clean_new
    data["status"] = "superseded"
    _atomic_write_json(fp, data)
    return data


def blackboard_post(
    *,
    scope: str,
    kind: str,
    message: str,
    author: str = "",
    key: str = "",
    tags: list[str] | None = None,
    status: str = "",
    payload: dict[str, Any] | None = None,
    strict_schema: bool = False,
    valid_from: str = "",
    invalid_at: str = "",
    superseded_by: str = "",
    trust_tier: str = "",
    receipt_verified: bool | None = None,
    supersedes: str = "",
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> dict[str, Any]:
    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope")
    norm_kind = str(kind or "").strip().lower()
    if norm_kind not in VALID_BLACKBOARD_KINDS:
        raise ValueError(
            f"Invalid blackboard kind {kind!r}; expected one of {sorted(VALID_BLACKBOARD_KINDS)}."
        )
    if not _is_nonempty_str(message):
        raise ValueError("Blackboard message must be a non-empty string.")

    raw_status = str(status or "").strip().lower()
    if raw_status:
        if raw_status not in VALID_BLACKBOARD_STATUSES:
            raise ValueError(
                f"Invalid blackboard status {status!r}; expected one of {sorted(VALID_BLACKBOARD_STATUSES)}."
            )
        norm_status = raw_status
    elif norm_kind == "blocker":
        norm_status = "open"
    else:
        norm_status = ""

    clean_payload: dict[str, Any] | None = None
    if payload is not None:
        clean_payload = _validate_blackboard_payload(payload)

    if strict_schema and norm_kind in BLACKBOARD_TYPED_SCHEMAS:
        expected_keys = BLACKBOARD_TYPED_SCHEMAS[norm_kind]
        if not clean_payload or not (set(clean_payload.keys()) & expected_keys):
            raise ValueError(
                f"Blackboard kind {norm_kind!r} with --strict-schema requires payload containing at least one of "
                f"{sorted(expected_keys)}."
            )

    clean_supersedes = str(supersedes or "").strip()
    graveyard_meta: dict[str, Any] = {}
    if norm_kind == "graveyard":
        has_receipt = _has_graveyard_receipt(clean_payload)
        raw_tier = str(trust_tier or "").strip().lower()
        if not raw_tier and clean_payload and isinstance(clean_payload.get("trust_tier"), str):
            raw_tier = str(clean_payload["trust_tier"]).strip().lower()
        if raw_tier:
            if raw_tier not in VALID_GRAVEYARD_TRUST_TIERS:
                raise ValueError(
                    f"Invalid graveyard trust_tier {raw_tier!r}; expected one of {sorted(VALID_GRAVEYARD_TRUST_TIERS)}."
                )
            eff_tier = raw_tier
        elif receipt_verified is True:
            eff_tier = "receipt_verified"
        elif receipt_verified is False:
            eff_tier = "unverified_note"
        else:
            eff_tier = "receipt_verified" if has_receipt else "unverified_note"

        if (eff_tier == "receipt_verified" or receipt_verified is True or strict_schema) and not has_receipt:
            raise ValueError(
                "Graveyard entry requires non-empty receipt evidence (`falsifying_receipt` or `falsified_by`) "
                "when trust_tier='receipt_verified' or --strict-schema is set."
            )
        if receipt_verified is False and eff_tier == "receipt_verified":
            raise ValueError(
                "Conflicting graveyard provenance: trust_tier='receipt_verified' cannot have receipt_verified=False."
            )
        eff_verified = bool(eff_tier == "receipt_verified" and has_receipt)

        raw_vf = str(valid_from or "").strip()
        if not raw_vf and clean_payload and isinstance(clean_payload.get("valid_from"), str):
            raw_vf = str(clean_payload["valid_from"]).strip()
        if raw_vf and _parse_iso_utc(raw_vf) is None:
            raise ValueError(f"Invalid graveyard valid_from timestamp: {raw_vf!r}")

        raw_ia = str(invalid_at or "").strip()
        if not raw_ia and clean_payload and isinstance(clean_payload.get("invalid_at"), str):
            raw_ia = str(clean_payload["invalid_at"]).strip()
        if raw_ia and _parse_iso_utc(raw_ia) is None:
            raise ValueError(f"Invalid graveyard invalid_at timestamp: {raw_ia!r}")

        raw_sb = str(superseded_by or "").strip()
        if not raw_sb and clean_payload and isinstance(clean_payload.get("superseded_by"), str):
            raw_sb = str(clean_payload["superseded_by"]).strip()

        graveyard_meta = {
            "valid_from": raw_vf,
            "invalid_at": raw_ia or None,
            "superseded_by": raw_sb or None,
            "trust_tier": eff_tier,
            "receipt_verified": eff_verified,
        }

    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    scope_dir = _assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")

    old_fp: pathlib.Path | None = None
    old_bytes: bytes | None = None
    if clean_supersedes:
        found = _find_blackboard_entry_file(scope_dir, bb_dir, clean_supersedes)
        if found is None:
            raise ValueError(
                f"Cannot supersede missing blackboard entry {clean_supersedes!r} in scope {safe_scope!r}."
            )
        old_fp = found[0]
        old_bytes = old_fp.read_bytes()

    created_ns, created_seq, ts_compact, created_utc = _stamp_now()
    token = secrets.token_hex(4)
    entry_id = f"bb-{ts_compact}-{token}"
    filename = f"{ts_compact}_{created_ns:020d}_{created_seq:06d}_{os.getpid()}_{token}.json"
    target = _assert_within_dir(scope_dir / filename, bb_dir, label="blackboard entry")
    clean_tags = [t.strip() for t in (tags or []) if isinstance(t, str) and t.strip()]
    entry: dict[str, Any] = {
        "id": entry_id,
        "scope": safe_scope,
        "kind": norm_kind,
        "author": str(author or "").strip(),
        "key": str(key or "").strip(),
        "message": str(message),
        "created_utc": created_utc,
        "created_ns": created_ns,
        "created_seq": created_seq,
        "tags": clean_tags,
    }
    if norm_status:
        entry["status"] = norm_status
    if clean_payload is not None:
        entry["payload"] = clean_payload
    if graveyard_meta:
        graveyard_meta["valid_from"] = graveyard_meta["valid_from"] or created_utc
        entry.update(graveyard_meta)
    if clean_supersedes:
        entry["supersedes"] = clean_supersedes

    _atomic_write_json(target, entry)
    if clean_supersedes:
        try:
            blackboard_supersede(
                scope=safe_scope,
                old_id=clean_supersedes,
                superseded_by=entry_id,
                invalid_at=created_utc,
                ops_dir=ops_dir,
                blackboard_dir=blackboard_dir,
                cwd=cwd,
            )
        except BaseException:
            try:
                if target.exists():
                    target.unlink()
            except OSError:
                pass
            if old_fp is not None and old_bytes is not None:
                try:
                    if not old_fp.exists() or old_fp.read_bytes() != old_bytes:
                        _atomic_write_bytes(old_fp, old_bytes)
                except BaseException:
                    pass
            raise
    return entry


def blackboard_read(
    *,
    scope: str = "",
    kind: str = "",
    entry_type: str = "",
    status: str = "",
    key: str = "",
    since_utc: str = "",
    limit: int = 0,
    for_injection: bool = False,
    include_superseded: bool = False,
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    since_dt: datetime | None = None
    if str(since_utc or "").strip():
        since_dt = _parse_iso_utc(since_utc)
        if since_dt is None:
            raise ValueError(f"Invalid --since-utc timestamp: {since_utc!r}")
    norm_kind_arg = str(kind or "").strip().lower()
    norm_type_arg = str(entry_type or "").strip().lower()
    if norm_kind_arg and norm_type_arg and norm_kind_arg != norm_type_arg:
        raise ValueError(
            f"Conflicting blackboard filters: --kind={kind!r} vs --type={entry_type!r}."
        )
    norm_kind = norm_kind_arg or norm_type_arg
    if norm_kind and norm_kind not in VALID_BLACKBOARD_KINDS:
        raise ValueError(
            f"Invalid blackboard kind {kind or entry_type!r}; expected one of {sorted(VALID_BLACKBOARD_KINDS)}."
        )
    norm_status = str(status or "").strip().lower()
    if norm_status and norm_status not in VALID_BLACKBOARD_STATUSES:
        raise ValueError(
            f"Invalid blackboard status {status!r}; expected one of {sorted(VALID_BLACKBOARD_STATUSES)}."
        )
    filter_key = str(key or "").strip()

    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope") if str(scope or "").strip() else ""
    if not bb_dir.exists():
        return []
    if safe_scope:
        scope_dirs = [_assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")]
    else:
        canon_bb = _canonical_path(bb_dir)
        scope_dirs = sorted(
            p for p in bb_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".") and _canonical_path(p).is_relative_to(canon_bb)
        )

    items: list[tuple[tuple[str, int, int, int, str], dict[str, Any]]] = []
    for sd in scope_dirs:
        if not sd.exists() or not sd.is_dir():
            continue
        for fp in sorted(sd.glob("*.json")):
            if fp.name.startswith("."):
                continue
            try:
                resolved_fp = _assert_within_dir(fp, bb_dir, label="blackboard entry")
                if not resolved_fp.is_file():
                    continue
                data = json.loads(resolved_fp.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    raise ValueError("entry root is not a JSON object")
            except Exception as exc:
                print(f"[blackboard] warning: skipping invalid entry {fp}: {exc}", file=sys.stderr)
                continue
            data_kind = str(data.get("kind") or "").strip().lower()
            data_status = str(data.get("status") or "").strip().lower()
            has_invalid_at = _is_nonempty_str(data.get("invalid_at"))
            has_superseded_by = _is_nonempty_str(data.get("superseded_by"))
            if for_injection:
                if data_kind == "graveyard":
                    if (
                        data.get("receipt_verified") is not True
                        or str(data.get("trust_tier") or "").strip().lower() != "receipt_verified"
                        or has_invalid_at
                        or has_superseded_by
                        or data_status == "superseded"
                    ):
                        continue
            elif not include_superseded and norm_status != "superseded":
                if has_invalid_at or has_superseded_by:
                    continue
            if norm_kind and data_kind != norm_kind:
                continue
            if norm_status and data_status != norm_status:
                continue
            if filter_key and str(data.get("key") or "").strip() != filter_key:
                continue
            if since_dt is not None:
                entry_dt = _parse_iso_utc(str(data.get("created_utc") or ""))
                if entry_dt is None or entry_dt < since_dt:
                    continue
            items.append((_blackboard_sort_key(data, fp.name), data))

    items.sort(key=lambda t: t[0])
    entries = [t[1] for t in items]
    if limit and limit > 0:
        entries = entries[-limit:]
    return entries


def blackboard_clear(
    *,
    scope: str,
    key: str = "",
    dry_run: bool = False,
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> dict[str, Any]:
    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope")
    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    scope_dir = _assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")
    if scope_dir == _canonical_path(bb_dir):
        raise ValueError("Refusing to clear the blackboard root directory directly.")
    if not scope_dir.exists() or not scope_dir.is_dir():
        return {"cleared": 0, "dry_run": bool(dry_run), "scope": safe_scope}
    filter_key = str(key or "").strip()
    cleared = 0
    for fp in sorted(scope_dir.glob("*.json")):
        if fp.name.startswith(".") or fp.is_symlink():
            continue
        resolved_fp = _assert_within_dir(fp, bb_dir, label="blackboard entry")
        if not resolved_fp.is_file():
            continue
        if filter_key:
            try:
                data = json.loads(resolved_fp.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if not isinstance(data, dict) or str(data.get("key") or "").strip() != filter_key:
                continue
        if not dry_run:
            resolved_fp.unlink()
        cleared += 1
    return {"cleared": cleared, "dry_run": bool(dry_run), "scope": safe_scope}


def cmd_board_post(args: argparse.Namespace) -> int:
    tags = [t.strip() for t in str(args.tags or "").split(",") if t.strip()]
    raw_payload = str(getattr(args, "payload_json", "") or "").strip()
    payload: dict[str, Any] | None = None
    if raw_payload:
        try:
            parsed = json.loads(raw_payload)
        except Exception as exc:
            print(json.dumps({"error": f"Invalid --payload-json: {exc}"}), file=sys.stderr, flush=True)
            return 2
        if not isinstance(parsed, dict):
            print(json.dumps({"error": "--payload-json must decode to a JSON object dict."}), file=sys.stderr, flush=True)
            return 2
        payload = parsed
    try:
        entry = blackboard_post(
            scope=args.scope,
            kind=args.kind,
            message=args.message,
            author=args.author,
            key=args.key,
            tags=tags,
            status=str(getattr(args, "status", "") or ""),
            payload=payload,
            strict_schema=bool(getattr(args, "strict_schema", False)),
            valid_from=str(getattr(args, "valid_from", "") or ""),
            invalid_at=str(getattr(args, "invalid_at", "") or ""),
            superseded_by=str(getattr(args, "superseded_by", "") or ""),
            trust_tier=str(getattr(args, "trust_tier", "") or ""),
            receipt_verified=getattr(args, "receipt_verified", None),
            supersedes=str(getattr(args, "supersedes", "") or ""),
            ops_dir=args.ops_dir,
            blackboard_dir=args.blackboard_dir,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    print(json.dumps(entry, indent=2), flush=True)
    return 0


def _format_compact_board_summary(entries: list[dict[str, Any]]) -> dict[str, Any]:
    by_kind: dict[str, int] = {}
    by_status: dict[str, int] = {}
    by_scope: dict[str, int] = {}
    receipt_verified_count = 0
    superseded_count = 0
    latest_created_utc = ""
    for e in entries:
        kind = str(e.get("kind") or "").strip().lower()
        if kind:
            by_kind[kind] = by_kind.get(kind, 0) + 1
        status = str(e.get("status") or "").strip().lower()
        if status:
            by_status[status] = by_status.get(status, 0) + 1
        scope = str(e.get("scope") or "").strip()
        if scope:
            by_scope[scope] = by_scope.get(scope, 0) + 1
        if e.get("receipt_verified") is True:
            receipt_verified_count += 1
        if (
            status == "superseded"
            or _is_nonempty_str(e.get("superseded_by"))
            or _is_nonempty_str(e.get("invalid_at"))
        ):
            superseded_count += 1
        created = str(e.get("created_utc") or "").strip()
        if created and created > latest_created_utc:
            latest_created_utc = created
    return {
        "total": len(entries),
        "by_kind": dict(sorted(by_kind.items())),
        "by_status": dict(sorted(by_status.items())),
        "by_scope": dict(sorted(by_scope.items())),
        "receipt_verified_count": receipt_verified_count,
        "superseded_count": superseded_count,
        "latest_created_utc": latest_created_utc,
    }


def cmd_board_read(args: argparse.Namespace) -> int:
    try:
        entries = blackboard_read(
            scope=args.scope,
            kind=args.kind,
            entry_type=str(getattr(args, "entry_type", "") or ""),
            status=str(getattr(args, "status", "") or ""),
            key=args.key,
            since_utc=args.since_utc,
            limit=args.limit,
            for_injection=bool(getattr(args, "for_injection", False)),
            include_superseded=bool(getattr(args, "include_superseded", False)),
            ops_dir=args.ops_dir,
            blackboard_dir=args.blackboard_dir,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    if bool(getattr(args, "summary", False)):
        print(json.dumps(_format_compact_board_summary(entries), separators=(",", ":")), flush=True)
    else:
        print(json.dumps(entries, indent=2), flush=True)
    return 0


def cmd_board_clear(args: argparse.Namespace) -> int:
    res = blackboard_clear(
        scope=args.scope,
        key=args.key,
        dry_run=bool(args.dry_run),
        ops_dir=args.ops_dir,
        blackboard_dir=args.blackboard_dir,
    )
    print(json.dumps(res, indent=2), flush=True)
    return 0


# ---------------------------------------------------------------------------
# Bi-Temporal Graveyard Scar Store v2.0 (.ops/graveyard.jsonl)
# ---------------------------------------------------------------------------

def resolve_graveyard_path(
    repo_root: str | pathlib.Path,
    *,
    graveyard_path: str | pathlib.Path | None = None,
) -> pathlib.Path:
    """Resolve append-only `.ops/graveyard.jsonl` path for a repository root."""
    if graveyard_path is not None and str(graveyard_path).strip():
        return pathlib.Path(graveyard_path).resolve()
    return config_loader.resolve_ops_root(repo_root) / "graveyard.jsonl"


def resolve_graveyard_index_path(
    repo_root: str | pathlib.Path,
    *,
    index_path: str | pathlib.Path | None = None,
) -> pathlib.Path:
    """Resolve compiled `.ops/graveyard_scars_index.json` path for a repository root."""
    if index_path is not None and str(index_path).strip():
        return pathlib.Path(index_path).resolve()
    return config_loader.resolve_ops_root(repo_root) / "graveyard_scars_index.json"


def _clean_tags(tags: Sequence[str] | None) -> list[str]:
    if not tags:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in tags:
        if not isinstance(raw, str):
            continue
        t = raw.strip()
        if not t:
            continue
        tl = t.lower()
        if tl not in seen:
            seen.add(tl)
            cleaned.append(t)
    return cleaned


def _clean_str_list(values: Sequence[str] | None) -> list[str]:
    if not values:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in values:
        if not isinstance(raw, str):
            continue
        item = raw.strip()
        if not item:
            continue
        key = item.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(item)
    return cleaned


def _clean_owned_globs(
    owned_globs: Sequence[str] | None,
    *,
    repo_root: str | pathlib.Path | None = None,
) -> list[str]:
    if not owned_globs:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in owned_globs:
        if not isinstance(raw, str):
            raise ValueError(f"owned_glob must be a string (got {type(raw).__name__}).")
        norm = _normalize_glob_pattern(raw, repo_root=repo_root)
        nl = norm.lower()
        if nl not in seen:
            seen.add(nl)
            cleaned.append(norm)
    return cleaned


def _clean_falsifying_receipt(value: str | list[str] | tuple[str, ...] | None) -> str | list[str]:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        items = [item.strip() for item in value if isinstance(item, str) and item.strip()]
        return items
    raise ValueError(
        f"falsifying_receipt must be a string or list of strings (got {type(value).__name__})."
    )


def _normalize_symptom_for_fp(text: str) -> str:
    s = _collapse_ws(text)
    s = _HEX_PREFIX_RE.sub("<N>", s)
    s = _LONG_HEX_RE.sub("<N>", s)
    s = _LINE_WORD_RE.sub("<N>", s)
    s = _LINE_COLON_RE.sub(":<N>", s)
    s = _DIGITS_4PLUS_RE.sub("<N>", s)
    return s.lower()[:240]


def compute_scar_fingerprint(
    source: str,
    symptom_pattern: str,
    globs: Sequence[str] = (),
    tools: Sequence[str] = (),
    symbols: Sequence[str] = (),
) -> str:
    """Compute deterministic `sha256:<hex>` fingerprint with normalized volatile tokens."""
    norm_source = str(source or "manual").strip().lower()
    norm_symptom = _normalize_symptom_for_fp(symptom_pattern)
    norm_globs: list[str] = []
    for g in globs or ():
        if not isinstance(g, str) or not g.strip():
            continue
        try:
            norm_globs.append(_normalize_glob_pattern(g).lower())
        except ValueError:
            norm_globs.append(g.strip().replace("\\", "/").lower())
    norm_tools = [t.strip().lower() for t in (tools or ()) if isinstance(t, str) and t.strip()]
    norm_symbols = [y.strip().lower() for y in (symbols or ()) if isinstance(y, str) and y.strip()]
    payload = {
        "s": norm_source,
        "p": norm_symptom,
        "g": sorted(set(norm_globs)),
        "t": sorted(set(norm_tools)),
        "y": sorted(set(norm_symbols)),
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"sha256:{digest}"


def derive_scar_id(fingerprint: str) -> str:
    """Derive deterministic `scar-<sha256[:12]>` from a `sha256:<hex>` or raw hex digest."""
    raw = str(fingerprint or "").strip()
    if raw.startswith("sha256:"):
        raw = raw[len("sha256:"):]
    if not raw:
        raise ValueError("Cannot derive scar_id from empty fingerprint.")
    return f"scar-{raw[:12].lower()}"


def _normalize_trigger_matcher(
    trigger_matcher: dict[str, Any] | None,
    *,
    fallback_globs: Sequence[str] = (),
    fallback_symbols: Sequence[str] = (),
    repo_root: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    tm = trigger_matcher if isinstance(trigger_matcher, dict) else {}
    raw_tools = tm.get("tools")
    tools = _clean_str_list(raw_tools if isinstance(raw_tools, (list, tuple)) else [])
    cmd_regex = str(tm.get("command_regex") or "").strip()
    raw_globs = tm.get("file_globs")
    if isinstance(raw_globs, (list, tuple)) and raw_globs:
        globs = _clean_owned_globs(raw_globs, repo_root=repo_root)
    else:
        globs = _clean_owned_globs(fallback_globs, repo_root=repo_root)
    raw_symbols = tm.get("symbols")
    if isinstance(raw_symbols, (list, tuple)) and raw_symbols:
        symbols = _clean_str_list(raw_symbols)
    else:
        symbols = _clean_str_list(fallback_symbols)
    return {
        "tools": tools,
        "command_regex": cmd_regex,
        "file_globs": globs,
        "symbols": symbols,
    }


def _extract_scar_id(rec: dict[str, Any]) -> str:
    return str(rec.get("scar_id") or rec.get("id") or "").strip()


def _infer_antibody_state(rec: dict[str, Any], *, now_dt: datetime) -> str:
    explicit = str(rec.get("antibody_state") or "").strip().lower()
    status = str(rec.get("status") or "").strip().lower()
    if _is_nonempty_str(rec.get("superseded_by")) or _is_nonempty_str(rec.get("invalid_at")) or status == "superseded" or explicit == "superseded":
        return "superseded"
    if explicit == "hardened_by_test" or status == "hardened_by_test":
        return "hardened_by_test"
    if explicit == "expired" or status == "expired":
        return "expired"
    raw_vt = rec.get("valid_to") or rec.get("expires_utc")
    if _is_nonempty_str(raw_vt):
        vt_dt = _parse_iso_utc(raw_vt)
        if vt_dt is not None and vt_dt <= now_dt:
            return "expired"
    firing = int(rec.get("firing_count") or 0)
    overrides = int(rec.get("override_count") or 0)
    if firing >= TREG_MIN_FIRINGS and (overrides / firing) > TREG_MAX_OVERRIDE_RATIO:
        return "expired"
    if explicit in VALID_ANTIBODY_STATES:
        return explicit
    if rec.get("quarantined") is True or status == "quarantined":
        return "expired"
    if str(rec.get("trust_tier") or "").strip().lower() == "receipt_verified" and rec.get("receipt_verified") is True and _has_graveyard_receipt(rec):
        return "active"
    return "candidate"


def _is_active_verified_scar(scar: dict[str, Any], *, now_dt: datetime) -> bool:
    if str(scar.get("trust_tier") or "").strip().lower() != "receipt_verified":
        return False
    if scar.get("receipt_verified") is not True:
        return False
    if not _has_graveyard_receipt(scar):
        return False
    if _has_invalid_receipt_sha256(scar):
        return False
    if scar.get("quarantined") is True:
        return False
    status = str(scar.get("status") or "").strip().lower()
    if status in ("superseded", "quarantined", "expired", "hardened_by_test"):
        return False
    if _is_nonempty_str(scar.get("superseded_by")) or _is_nonempty_str(scar.get("invalid_at")):
        return False
    raw_vt = scar.get("valid_to") or scar.get("expires_utc")
    if _is_nonempty_str(raw_vt):
        vt_dt = _parse_iso_utc(raw_vt)
        if vt_dt is not None and vt_dt <= now_dt:
            return False
    firing = int(scar.get("firing_count") or 0)
    overrides = int(scar.get("override_count") or 0)
    if firing >= TREG_MIN_FIRINGS and (overrides / firing) > TREG_MAX_OVERRIDE_RATIO:
        return False
    state = str(scar.get("antibody_state") or "").strip().lower()
    if state and state != "active":
        return False
    return True


def _migrate_1_0_to_2_0(rec: dict[str, Any]) -> dict[str, Any]:
    """Losslessly upgrade a v1.0 graveyard record (scar or event) to v2.0, preserving unknown fields."""
    out = dict(rec)
    event = str(out.get("event") or "").strip().lower()
    if event in ("hit", "prevented", "harden", "supersede", "quarantine", "expire"):
        out["schema_version"] = "2.0"
        return out

    scar_id = _extract_scar_id(out)
    symptom = str(out.get("symptom_pattern") or out.get("summary") or out.get("title") or "").strip()
    advice = _truncate_text(
        str(out.get("antibody_advice") or out.get("do_instead") or ""),
        MAX_ANTIBODY_ADVICE_CHARS,
    )
    raw_globs = out.get("owned_globs") if isinstance(out.get("owned_globs"), list) else []
    raw_tags = out.get("tags") if isinstance(out.get("tags"), list) else []
    existing_tm = out.get("trigger_matcher") if isinstance(out.get("trigger_matcher"), dict) else None
    tm = _normalize_trigger_matcher(
        existing_tm,
        fallback_globs=[g for g in raw_globs if isinstance(g, str)],
        fallback_symbols=[t for t in raw_tags if isinstance(t, str)],
    )
    source = str(out.get("source") or "manual").strip().lower()
    if source not in VALID_GRAVEYARD_SOURCES:
        source = "manual"
    severity = str(out.get("severity") or "P1").strip().upper()
    if severity not in VALID_SEVERITIES:
        severity = "P1"

    fp = str(out.get("fingerprint") or "").strip()
    if not fp:
        fp = compute_scar_fingerprint(source, symptom, tm["file_globs"], tm["tools"], tm["symbols"])

    if not scar_id:
        scar_id = derive_scar_id(fp)

    valid_to = out.get("valid_to")
    if valid_to is None:
        valid_to = out.get("invalid_at") or out.get("expires_utc") or None

    now_dt = datetime.now(timezone.utc)
    state = _infer_antibody_state(out, now_dt=now_dt)

    out["schema_version"] = "2.0"
    out["scar_id"] = scar_id
    out["id"] = scar_id
    out["fingerprint"] = fp
    out["source"] = source
    out["antibody_state"] = state
    out["severity"] = severity
    out["symptom_pattern"] = symptom
    out["summary"] = symptom
    out["trigger_matcher"] = tm
    out["owned_globs"] = list(tm["file_globs"])
    out["antibody_advice"] = advice
    if advice:
        out["do_instead"] = advice
    out.setdefault("repro_test_path", None)
    out.setdefault("valid_from", out.get("created_utc") or _utc_now_iso())
    out["valid_to"] = valid_to
    if valid_to is not None and out.get("expires_utc") is None:
        out["expires_utc"] = valid_to
    out.setdefault("superseded_by", None)
    out.setdefault("expiry_condition", "")
    out.setdefault("reason", "")
    out.setdefault("hit_count", 1)
    out.setdefault("prevented_count", 0)
    out.setdefault("override_count", 0)
    out.setdefault("firing_count", 0)
    out.setdefault("last_seen_utc", out.get("created_utc") or _utc_now_iso())
    out.setdefault("trust_tier", "unverified_note")
    out.setdefault("receipt_verified", bool(out.get("trust_tier") == "receipt_verified" and _has_graveyard_receipt(out)))
    out.setdefault("falsifying_receipt", "")
    out.setdefault("target_ast_hash", "")
    out.setdefault("e_value", 1.0)
    out.setdefault("quarantined", False)
    out.setdefault("mast_code", "")
    out.setdefault("repo_scope", "")
    out.setdefault("status", "quarantined" if out.get("quarantined") is True else state)
    out.setdefault("tags", list(raw_tags))
    return out


MIGRATORS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "1.0->2.0": _migrate_1_0_to_2_0,
}


def _load_graveyard_records(path: pathlib.Path) -> list[dict[str, Any]]:
    """Read `.ops/graveyard.jsonl` resiliently, skipping blank and corrupt lines."""
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise ValueError("JSONL line root is not a JSON object")
        except Exception as exc:
            print(
                f"[graveyard] warning: skipping corrupt line {path}:{line_no}: {exc}",
                file=sys.stderr,
            )
            continue
        records.append(obj)
    return records


def _materialize_graveyard_scars(
    path: pathlib.Path,
    *,
    now_dt: datetime | None = None,
) -> list[dict[str, Any]]:
    """Fold append-only scar and lifecycle events (`hit`, `prevented`, `harden`, `supersede`, `quarantine`, `expire`)."""
    eff_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
    if eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)

    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    pending_events: list[dict[str, Any]] = []

    for rec in _load_graveyard_records(path):
        event = str(rec.get("event") or "").strip().lower()
        if event in ("hit", "prevented", "harden", "supersede", "quarantine", "expire"):
            pending_events.append(rec)
            continue

        rec_id = _extract_scar_id(rec)
        if not rec_id:
            continue
        scar = dict(rec)
        scar["id"] = rec_id
        scar.setdefault("scar_id", rec_id)
        if "hit_count" not in scar:
            scar["hit_count"] = 1
        if "prevented_count" not in scar:
            scar["prevented_count"] = 0
        if "override_count" not in scar:
            scar["override_count"] = 0
        if "firing_count" not in scar:
            scar["firing_count"] = 0
        if rec_id not in by_id:
            order.append(rec_id)
        by_id[rec_id] = scar

        inline_supersedes = str(scar.get("supersedes") or "").strip()
        if inline_supersedes:
            inv_at = str(scar.get("valid_from") or scar.get("created_utc") or "").strip() or None
            pending_events.append({
                "event": "supersede",
                "target_id": inline_supersedes,
                "superseded_by": rec_id,
                "invalid_at": inv_at,
            })

    for ev in pending_events:
        event = str(ev.get("event") or "").strip().lower()
        target_id = str(ev.get("target_id") or ev.get("scar_id") or "").strip()
        target = by_id.get(target_id)
        if target is None:
            continue
        if event == "supersede":
            sup_by = str(ev.get("superseded_by") or "").strip()
            inv_at = str(ev.get("invalid_at") or "").strip() or None
            if sup_by:
                target["superseded_by"] = sup_by
                if inv_at:
                    target["invalid_at"] = inv_at
                    target["valid_to"] = inv_at
                target["status"] = "superseded"
                target["antibody_state"] = "superseded"
        elif event == "quarantine":
            q_reason = str(ev.get("reason") or "").strip()
            raw_e = ev.get("e_value")
            q_e_value = float(raw_e) if raw_e is not None and not isinstance(raw_e, bool) else None
            q_utc = str(ev.get("quarantined_utc") or ev.get("created_utc") or "").strip()
            target["quarantined"] = True
            target["status"] = "quarantined"
            target["antibody_state"] = "expired"
            target["quarantine_reason"] = q_reason
            target["quarantined_utc"] = q_utc
            if q_e_value is not None:
                target["e_value"] = float(q_e_value)
        elif event == "hit":
            target["hit_count"] = int(target.get("hit_count") or 0) + 1
            seen_utc = str(ev.get("last_seen_utc") or ev.get("created_utc") or "").strip()
            if seen_utc:
                target["last_seen_utc"] = seen_utc
        elif event == "prevented":
            target["prevented_count"] = int(target.get("prevented_count") or 0) + 1
            target["firing_count"] = int(target.get("firing_count") or 0) + 1
            if ev.get("override") is True:
                target["override_count"] = int(target.get("override_count") or 0) + 1
            seen_utc = str(ev.get("last_seen_utc") or ev.get("created_utc") or "").strip()
            if seen_utc:
                target["last_seen_utc"] = seen_utc
        elif event == "harden":
            repro = str(ev.get("repro_test_path") or "").strip()
            if repro:
                target["repro_test_path"] = repro
            target["antibody_state"] = "hardened_by_test"
            target["status"] = "hardened_by_test"
        elif event == "expire":
            exp_cond = str(ev.get("expiry_condition") or ev.get("reason") or "expired").strip()
            vt = str(ev.get("valid_to") or ev.get("created_utc") or "").strip() or None
            target["antibody_state"] = "expired"
            target["status"] = "expired"
            target["expiry_condition"] = exp_cond
            if vt:
                target["valid_to"] = vt
                target["expires_utc"] = vt

    # Apply automatic Treg override decay and TTL expiry.
    result: list[dict[str, Any]] = []
    for sid in order:
        scar = by_id[sid]
        state = str(scar.get("antibody_state") or "").strip().lower()
        status = str(scar.get("status") or "").strip().lower()
        if state not in ("superseded", "hardened_by_test", "expired") and status not in ("superseded", "quarantined", "hardened_by_test", "expired"):
            firing = int(scar.get("firing_count") or 0)
            overrides = int(scar.get("override_count") or 0)
            if firing >= TREG_MIN_FIRINGS and (overrides / firing) > TREG_MAX_OVERRIDE_RATIO:
                scar["antibody_state"] = "expired"
                scar["status"] = "expired"
                scar["expiry_condition"] = "treg_override_decay"
            else:
                raw_vt = scar.get("valid_to") or scar.get("expires_utc")
                if _is_nonempty_str(raw_vt):
                    vt_dt = _parse_iso_utc(raw_vt)
                    if vt_dt is not None and vt_dt <= eff_now:
                        scar["antibody_state"] = "expired"
                        scar["status"] = "expired"
                        if not _is_nonempty_str(scar.get("expiry_condition")):
                            scar["expiry_condition"] = "ttl_expired"
        result.append(scar)
    return result


def _scar_sort_key(scar: dict[str, Any]) -> tuple[float, int, int, str]:
    vf_dt = _parse_iso_utc(str(scar.get("valid_from") or ""))
    if vf_dt is None:
        vf_dt = _parse_iso_utc(str(scar.get("created_utc") or ""))
    vf_ts = vf_dt.timestamp() if vf_dt is not None else 0.0
    raw_ns = scar.get("created_ns")
    ns = raw_ns if isinstance(raw_ns, int) and not isinstance(raw_ns, bool) else 0
    raw_seq = scar.get("created_seq")
    seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else 0
    return (vf_ts, ns, seq, _extract_scar_id(scar))


def compute_ast_hash(file_path: pathlib.Path | str) -> str:
    """Compute a deterministic SHA-256 hash for a file (AST dump for valid Python, raw bytes otherwise)."""
    path = pathlib.Path(file_path)
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    if path.suffix.lower() == ".py":
        try:
            src = raw.decode("utf-8", errors="replace")
            tree = ast.parse(src)
            return hashlib.sha256(ast.dump(tree, include_attributes=False).encode("utf-8")).hexdigest()
        except SyntaxError:
            pass
    return hashlib.sha256(raw).hexdigest()


def update_guard_e_value(
    current_e: float,
    *,
    is_false_positive: bool,
    lr_fp: float = 4.0,
    lr_tp: float = 0.75,
    threshold: float = 20.0,
) -> dict[str, Any]:
    """Update a sequential e-process value for a graveyard guard after a hit observation."""
    prev = float(current_e)
    if is_false_positive:
        next_e = prev * float(lr_fp)
    else:
        next_e = max(1.0, prev * float(lr_tp))
    return {
        "previous_e": prev,
        "e_value": next_e,
        "threshold": float(threshold),
        "quarantined": bool(next_e >= float(threshold)),
        "is_false_positive": bool(is_false_positive),
    }


def _record_graveyard_scar_unlocked(
    gy_path: pathlib.Path,
    *,
    summary: str = "",
    trust_tier: str = "receipt_verified",
    receipt_verified: bool | None = None,
    falsifying_receipt: str | list[str] | tuple[str, ...] = "",
    falsifying_receipt_sha256: str = "",
    owned_globs: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    valid_from: str = "",
    invalid_at: str | None = None,
    valid_to: str | None = None,
    superseded_by: str | None = None,
    supersedes: str = "",
    do_instead: str = "",
    boundary_conditions: str = "",
    author: str = "",
    scar_id: str = "",
    repo_scope: str = "",
    target_ast_hash: str = "",
    reason: str = "",
    expires_utc: str | None = None,
    e_value: float = 1.0,
    quarantined: bool = False,
    source: str = "manual",
    antibody_state: str = "",
    severity: str = "P1",
    symptom_pattern: str = "",
    trigger_matcher: dict[str, Any] | None = None,
    antibody_advice: str = "",
    repro_test_path: str = "",
    expiry_condition: str = "",
    hit_count: int = 1,
    prevented_count: int = 0,
    override_count: int = 0,
    firing_count: int = 0,
    last_seen_utc: str = "",
    mast_code: str = "",
    ttl_days: int | float | None = None,
    fingerprint: str = "",
    repo_root: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    eff_symptom = str(symptom_pattern or summary or "").strip()
    if not eff_symptom:
        raise ValueError("Graveyard scar `summary` / `symptom_pattern` must be a non-empty string.")

    norm_tier = str(trust_tier or "").strip().lower()
    if norm_tier not in VALID_GRAVEYARD_TRUST_TIERS:
        raise ValueError(
            f"Invalid graveyard trust_tier {trust_tier!r}; expected one of {sorted(VALID_GRAVEYARD_TRUST_TIERS)}."
        )

    raw_receipt_sha = "" if falsifying_receipt_sha256 is None else falsifying_receipt_sha256
    if not isinstance(raw_receipt_sha, str):
        raise ValueError(
            "Invalid falsifying_receipt_sha256: expected 64-hex SHA-256 digest (optional 'sha256:' prefix)."
        )
    eff_receipt_sha256 = ""
    if raw_receipt_sha.strip():
        ok_sha, sha_or_err = _validate_falsifying_receipt_sha256(raw_receipt_sha)
        if not ok_sha:
            raise ValueError(sha_or_err)
        eff_receipt_sha256 = sha_or_err

    clean_receipt = _clean_falsifying_receipt(falsifying_receipt)
    has_receipt = _has_graveyard_receipt(
        {
            "falsifying_receipt": clean_receipt,
            "falsifying_receipt_sha256": eff_receipt_sha256 or None,
        }
    )
    if norm_tier == "receipt_verified" and not has_receipt:
        raise ValueError(
            "Graveyard scar requires non-empty `falsifying_receipt` when trust_tier='receipt_verified'."
        )
    if norm_tier == "receipt_verified" and receipt_verified is False:
        raise ValueError(
            "Conflicting provenance (NC-RSI-1): trust_tier='receipt_verified' cannot have receipt_verified=False."
        )
    if norm_tier == "receipt_verified" and not eff_receipt_sha256:
        receipt_items = [clean_receipt] if isinstance(clean_receipt, str) else list(clean_receipt)
        if not any(_is_valid_receipt_value(item) for item in receipt_items):
            raise ValueError(
                "NC-RSI-1: `falsifying_receipt` for trust_tier='receipt_verified' must be a verifiable SHA-256 digest, JSON receipt, existing file path, or structured command-exit receipt."
            )
        for item in receipt_items:
            if _is_valid_sha256_digest(item):
                eff_receipt_sha256 = _normalize_sha256_digest(item)
                break
        if not eff_receipt_sha256:
            for item in receipt_items:
                try:
                    p = pathlib.Path(item)
                    if len(item) < 1024 and p.is_file():
                        eff_receipt_sha256 = _sha256_file(p)
                        break
                except (OSError, ValueError):
                    continue

    norm_source = str(source or "manual").strip().lower()
    if norm_source not in VALID_GRAVEYARD_SOURCES:
        raise ValueError(
            f"Invalid graveyard source {source!r}; expected one of {sorted(VALID_GRAVEYARD_SOURCES)}."
        )

    norm_severity = str(severity or "P1").strip().upper()
    if norm_severity not in VALID_SEVERITIES:
        raise ValueError(
            f"Invalid graveyard severity {severity!r}; expected one of {sorted(VALID_SEVERITIES)}."
        )

    raw_state = str(antibody_state or "").strip().lower()
    if raw_state and raw_state not in VALID_ANTIBODY_STATES:
        raise ValueError(
            f"Invalid graveyard antibody_state {antibody_state!r}; expected one of {sorted(VALID_ANTIBODY_STATES)}."
        )

    raw_vf = str(valid_from or "").strip()
    if raw_vf and _parse_iso_utc(raw_vf) is None:
        raise ValueError(f"Invalid graveyard scar `valid_from` timestamp: {valid_from!r}")

    raw_ia = str(invalid_at or "").strip() if invalid_at is not None else ""
    if raw_ia and _parse_iso_utc(raw_ia) is None:
        raise ValueError(f"Invalid graveyard scar `invalid_at` timestamp: {invalid_at!r}")

    raw_vt = str(valid_to or "").strip() if valid_to is not None else ""
    if raw_vt and _parse_iso_utc(raw_vt) is None:
        raise ValueError(f"Invalid graveyard scar `valid_to` timestamp: {valid_to!r}")

    raw_exp = str(expires_utc or "").strip() if expires_utc is not None else ""
    if raw_exp and _parse_iso_utc(raw_exp) is None:
        raise ValueError(f"Invalid graveyard scar `expires_utc` timestamp: {expires_utc!r}")

    if isinstance(e_value, bool) or not math.isfinite(float(e_value)):
        raise ValueError(f"Graveyard scar `e_value` must be a finite float (got {e_value!r}).")
    eff_e_value = float(e_value)

    clean_sb = str(superseded_by or "").strip() or None
    clean_supersedes = str(supersedes or "").strip()
    clean_globs = _clean_owned_globs(owned_globs, repo_root=repo_root)
    clean_tags = _clean_tags(tags)
    tm = _normalize_trigger_matcher(
        trigger_matcher,
        fallback_globs=clean_globs,
        fallback_symbols=clean_tags,
        repo_root=repo_root,
    )
    eff_globs = list(tm["file_globs"])
    eff_advice = _truncate_text(str(antibody_advice or do_instead or ""), MAX_ANTIBODY_ADVICE_CHARS)

    if clean_supersedes:
        existing_ids = {_extract_scar_id(s) for s in _materialize_graveyard_scars(gy_path)}
        if clean_supersedes not in existing_ids:
            raise ValueError(
                f"Cannot supersede missing graveyard scar {clean_supersedes!r} in {gy_path}."
            )

    created_ns, created_seq, _ts_compact, created_utc = _stamp_now()
    eff_vf = raw_vf or created_utc

    eff_valid_to: str | None = raw_vt or raw_exp or raw_ia or None
    eff_expires_utc: str | None = raw_exp or raw_vt or None
    if eff_valid_to is None and ttl_days is not None:
        base_dt = _parse_iso_utc(eff_vf) or datetime.now(timezone.utc)
        ttl_dt = base_dt + timedelta(days=float(ttl_days))
        eff_valid_to = ttl_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        eff_expires_utc = eff_valid_to

    eff_fp = str(fingerprint or "").strip() or compute_scar_fingerprint(
        norm_source,
        eff_symptom,
        tm["file_globs"],
        tm["tools"],
        tm["symbols"],
    )
    eff_id = str(scar_id or "").strip() or derive_scar_id(eff_fp)
    eff_receipt_verified = bool(norm_tier == "receipt_verified" and has_receipt)

    if raw_state:
        eff_state = raw_state
    elif clean_sb or raw_ia:
        eff_state = "superseded"
    elif quarantined:
        eff_state = "expired"
    elif eff_receipt_verified:
        eff_state = "active"
    else:
        eff_state = "candidate"

    eff_status = "quarantined" if quarantined else eff_state

    record: dict[str, Any] = {
        "schema_version": GRAVEYARD_SCHEMA_VERSION,
        "scar_id": eff_id,
        "id": eff_id,
        "fingerprint": eff_fp,
        "source": norm_source,
        "antibody_state": eff_state,
        "status": eff_status,
        "severity": norm_severity,
        "symptom_pattern": eff_symptom,
        "summary": eff_symptom,
        "trigger_matcher": tm,
        "owned_globs": eff_globs,
        "tags": clean_tags,
        "antibody_advice": eff_advice,
        "repro_test_path": str(repro_test_path or "").strip() or None,
        "trust_tier": norm_tier,
        "receipt_verified": eff_receipt_verified,
        "falsifying_receipt": clean_receipt if has_receipt else "",
        "valid_from": eff_vf,
        "valid_to": eff_valid_to,
        "invalid_at": raw_ia or None,
        "superseded_by": clean_sb,
        "expiry_condition": str(expiry_condition or "").strip(),
        "repo_scope": str(repo_scope or "").strip(),
        "target_ast_hash": str(target_ast_hash or "").strip(),
        "reason": str(reason or "").strip(),
        "expires_utc": eff_expires_utc,
        "hit_count": max(0, int(hit_count)),
        "prevented_count": max(0, int(prevented_count)),
        "override_count": max(0, int(override_count)),
        "firing_count": max(0, int(firing_count)),
        "last_seen_utc": str(last_seen_utc or "").strip() or created_utc,
        "e_value": eff_e_value,
        "quarantined": bool(quarantined),
        "mast_code": str(mast_code or "").strip(),
        "created_utc": created_utc,
        "created_ns": created_ns,
        "created_seq": created_seq,
    }
    if eff_advice:
        record["do_instead"] = eff_advice
    if eff_receipt_sha256:
        record["falsifying_receipt_sha256"] = eff_receipt_sha256
    if _is_nonempty_str(boundary_conditions):
        record["boundary_conditions"] = str(boundary_conditions).strip()
    if _is_nonempty_str(author):
        record["author"] = str(author).strip()
    if clean_supersedes:
        record["supersedes"] = clean_supersedes

    _append_jsonl_line_unlocked(gy_path, record)
    return record


def record_graveyard_scar(
    repo_root: str | pathlib.Path,
    *,
    summary: str = "",
    trust_tier: str = "receipt_verified",
    receipt_verified: bool | None = None,
    falsifying_receipt: str | list[str] | tuple[str, ...] = "",
    falsifying_receipt_sha256: str = "",
    owned_globs: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    valid_from: str = "",
    invalid_at: str | None = None,
    valid_to: str | None = None,
    superseded_by: str | None = None,
    supersedes: str = "",
    do_instead: str = "",
    boundary_conditions: str = "",
    author: str = "",
    scar_id: str = "",
    repo_scope: str = "",
    target_ast_hash: str = "",
    reason: str = "",
    expires_utc: str | None = None,
    e_value: float = 1.0,
    quarantined: bool = False,
    source: str = "manual",
    antibody_state: str = "",
    severity: str = "P1",
    symptom_pattern: str = "",
    trigger_matcher: dict[str, Any] | None = None,
    antibody_advice: str = "",
    repro_test_path: str = "",
    expiry_condition: str = "",
    hit_count: int = 1,
    prevented_count: int = 0,
    override_count: int = 0,
    firing_count: int = 0,
    last_seen_utc: str = "",
    mast_code: str = "",
    ttl_days: int | float | None = None,
    fingerprint: str = "",
    graveyard_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Validate and append a v2.0 bi-temporal scar record to `.ops/graveyard.jsonl`."""
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            return _record_graveyard_scar_unlocked(
                gy_path,
                summary=summary,
                trust_tier=trust_tier,
                receipt_verified=receipt_verified,
                falsifying_receipt=falsifying_receipt,
                falsifying_receipt_sha256=falsifying_receipt_sha256,
                owned_globs=owned_globs,
                tags=tags,
                valid_from=valid_from,
                invalid_at=invalid_at,
                valid_to=valid_to,
                superseded_by=superseded_by,
                supersedes=supersedes,
                do_instead=do_instead,
                boundary_conditions=boundary_conditions,
                author=author,
                scar_id=scar_id,
                repo_scope=repo_scope,
                target_ast_hash=target_ast_hash,
                reason=reason,
                expires_utc=expires_utc,
                e_value=e_value,
                quarantined=quarantined,
                source=source,
                antibody_state=antibody_state,
                severity=severity,
                symptom_pattern=symptom_pattern,
                trigger_matcher=trigger_matcher,
                antibody_advice=antibody_advice,
                repro_test_path=repro_test_path,
                expiry_condition=expiry_condition,
                hit_count=hit_count,
                prevented_count=prevented_count,
                override_count=override_count,
                firing_count=firing_count,
                last_seen_utc=last_seen_utc,
                mast_code=mast_code,
                ttl_days=ttl_days,
                fingerprint=fingerprint,
                repo_root=repo_root,
            )


def _append_lifecycle_event_unlocked(
    gy_path: pathlib.Path,
    *,
    event_kind: str,
    target_id: str,
    prefix: str,
    fields: dict[str, Any] | None = None,
    require_exists: bool = True,
) -> dict[str, Any]:
    clean_id = str(target_id or "").strip()
    if not clean_id:
        raise ValueError(f"Event {event_kind!r} target `scar_id` must be a non-empty string.")
    if require_exists:
        existing_ids = {_extract_scar_id(s) for s in _materialize_graveyard_scars(gy_path)}
        if clean_id not in existing_ids:
            raise ValueError(f"Graveyard scar {clean_id!r} not found in {gy_path}.")
    created_ns, created_seq, ts_compact, created_utc = _stamp_now()
    event: dict[str, Any] = {
        "schema_version": GRAVEYARD_SCHEMA_VERSION,
        "event": event_kind,
        "id": f"{prefix}-{ts_compact}-{secrets.token_hex(4)}",
        "target_id": clean_id,
        "created_utc": created_utc,
        "created_ns": created_ns,
        "created_seq": created_seq,
    }
    if fields:
        event.update(fields)
    _append_jsonl_line_unlocked(gy_path, event)
    return event


def record_scar_hit(
    repo_root: pathlib.Path | str,
    scar_id: str,
    *,
    reason: str = "",
    last_seen_utc: str = "",
    graveyard_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Append a `hit` event incrementing `hit_count` and updating `last_seen_utc`."""
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    fields: dict[str, Any] = {"last_seen_utc": str(last_seen_utc or "").strip() or _utc_now_iso()}
    if _is_nonempty_str(reason):
        fields["reason"] = str(reason).strip()
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            return _append_lifecycle_event_unlocked(
                gy_path, event_kind="hit", target_id=scar_id, prefix="hit", fields=fields
            )


def record_scar_prevented(
    repo_root: pathlib.Path | str,
    scar_id: str,
    *,
    override: bool = False,
    reason: str = "",
    graveyard_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Append a `prevented` event incrementing `prevented_count`/`firing_count` (and `override_count` if overridden)."""
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    fields: dict[str, Any] = {
        "override": bool(override),
        "last_seen_utc": _utc_now_iso(),
    }
    if _is_nonempty_str(reason):
        fields["reason"] = str(reason).strip()
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            return _append_lifecycle_event_unlocked(
                gy_path, event_kind="prevented", target_id=scar_id, prefix="prev", fields=fields
            )


def quarantine_graveyard_scar(
    repo_root: pathlib.Path | str,
    scar_id: str,
    *,
    reason: str,
    e_value: float | None = None,
    graveyard_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Append a quarantine event for an existing graveyard scar (never rewrites prior lines)."""
    clean_id = str(scar_id or "").strip()
    clean_reason = str(reason or "").strip()
    if not clean_id:
        raise ValueError("Quarantined scar id (`scar_id`) must be a non-empty string.")
    if not clean_reason:
        raise ValueError("Quarantine `reason` must be a non-empty string.")

    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            return _append_lifecycle_event_unlocked(
                gy_path,
                event_kind="quarantine",
                target_id=clean_id,
                prefix="quar",
                fields={
                    "reason": clean_reason,
                    "e_value": float(e_value) if e_value is not None else None,
                    "quarantined_utc": _utc_now_iso(),
                },
            )


def supersede_graveyard_scar(
    repo_root: str | pathlib.Path,
    *,
    old_id: str,
    superseded_by: str,
    invalid_at: str = "",
    reason: str = "",
    graveyard_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Append a bi-temporal supersession event to `.ops/graveyard.jsonl` (never rewrites prior lines)."""
    clean_old = str(old_id or "").strip()
    clean_new = str(superseded_by or "").strip()
    if not clean_old:
        raise ValueError("Superseded scar id (`old_id`) must be a non-empty string.")
    if not clean_new:
        raise ValueError("`superseded_by` must be a non-empty scar id string.")
    if clean_old == clean_new:
        raise ValueError(f"Graveyard scar {clean_old!r} cannot supersede itself.")

    raw_ia = str(invalid_at or "").strip()
    if raw_ia and _parse_iso_utc(raw_ia) is None:
        raise ValueError(f"Invalid `invalid_at` timestamp: {invalid_at!r}")

    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    fields: dict[str, Any] = {
        "superseded_by": clean_new,
        "invalid_at": raw_ia or _utc_now_iso(),
    }
    if _is_nonempty_str(reason):
        fields["reason"] = str(reason).strip()

    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            return _append_lifecycle_event_unlocked(
                gy_path,
                event_kind="supersede",
                target_id=clean_old,
                prefix="sup",
                fields=fields,
            )


def expire_graveyard_scar(
    repo_root: pathlib.Path | str,
    scar_id: str,
    *,
    expiry_condition: str = "manual_expiry",
    reason: str = "",
    valid_to: str = "",
    graveyard_path: pathlib.Path | str | None = None,
    index_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Append an `expire` event and rebuild the active index atomically."""
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    idx_path = resolve_graveyard_index_path(repo_root, index_path=index_path)
    fields: dict[str, Any] = {
        "expiry_condition": str(expiry_condition or "manual_expiry").strip(),
        "valid_to": str(valid_to or "").strip() or _utc_now_iso(),
    }
    if _is_nonempty_str(reason):
        fields["reason"] = str(reason).strip()
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            ev = _append_lifecycle_event_unlocked(
                gy_path, event_kind="expire", target_id=scar_id, prefix="exp", fields=fields
            )
            _compile_graveyard_index_unlocked(gy_path, idx_path)
            return ev


def harden_scar(
    repo_root: pathlib.Path | str,
    scar_id: str,
    repro_test_path: str,
    *,
    graveyard_path: pathlib.Path | str | None = None,
    index_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Mark a scar as `hardened_by_test` and immediately rebuild index to remove prompt warning."""
    clean_repro = str(repro_test_path or "").strip()
    if not clean_repro:
        raise ValueError("`repro_test_path` must be a non-empty path string.")
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    idx_path = resolve_graveyard_index_path(repo_root, index_path=index_path)
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            ev = _append_lifecycle_event_unlocked(
                gy_path,
                event_kind="harden",
                target_id=scar_id,
                prefix="hard",
                fields={"repro_test_path": clean_repro},
            )
            idx = _compile_graveyard_index_unlocked(gy_path, idx_path)
            ev["index_active_count"] = idx["active_count"]
            return ev


# ---------------------------------------------------------------------------
# Index Compiler (<10ms Atomic Active-Only Index)
# ---------------------------------------------------------------------------

def _sha256_file(path: pathlib.Path) -> str:
    if not path.is_file():
        return f"sha256:{hashlib.sha256(b'').hexdigest()}"
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return f"sha256:{h.hexdigest()}"


def _glob_prefix_key(glob_pat: str) -> str:
    norm = str(glob_pat or "").replace("\\", "/").strip().lower()
    if not norm:
        return ""
    for ch in ("*", "?", "["):
        idx = norm.find(ch)
        if idx >= 0:
            prefix = norm[:idx].rstrip("/")
            return prefix + "/" if prefix else "*"
    return norm


def _extract_tokens(scar: dict[str, Any]) -> list[str]:
    tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), dict) else {}
    raw_parts: list[str] = []
    for sym in tm.get("symbols") or ():
        if isinstance(sym, str) and sym.strip():
            raw_parts.append(sym.strip().lower())
    for tag in scar.get("tags") or ():
        if isinstance(tag, str) and tag.strip():
            raw_parts.append(tag.strip().lower())
    symptom = str(scar.get("symptom_pattern") or scar.get("summary") or "").lower()
    for tok in _TOKEN_SPLIT_RE.split(symptom):
        if len(tok) >= 3 and tok not in _TOKEN_STOPWORDS and not tok.isdigit():
            raw_parts.append(tok)
    seen: set[str] = set()
    out: list[str] = []
    for part in raw_parts:
        if part not in seen:
            seen.add(part)
            out.append(part)
    return out[:24]


def _scar_utility(scar: dict[str, Any], *, now_dt: datetime) -> float:
    sev = str(scar.get("severity") or "P1").strip().upper()
    sev_w = SEVERITY_WEIGHTS.get(sev, 5.0)
    prevented = max(0, int(scar.get("prevented_count") or 0))
    hits = max(0, int(scar.get("hit_count") or 0))
    last_dt = _parse_iso_utc(scar.get("last_seen_utc") or scar.get("created_utc")) or now_dt
    age_days = max(0.0, (now_dt - last_dt).total_seconds() / 86400.0)
    return (sev_w + (2.0 * prevented) + hits) / (1.0 + (age_days / 30.0))


def _compile_graveyard_index_unlocked(
    gy_path: pathlib.Path,
    idx_path: pathlib.Path,
    *,
    max_active: int = DEFAULT_MAX_ACTIVE_SCARS,
    assert_under_ms: float | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    now_dt = _parse_iso_utc(now_utc) if _is_nonempty_str(now_utc) else datetime.now(timezone.utc)
    if now_dt is None:
        raise ValueError(f"Invalid `now_utc` timestamp: {now_utc!r}")

    cap = max(0, int(max_active))
    materialized = _materialize_graveyard_scars(gy_path, now_dt=now_dt)
    invalid_receipt_ids: list[str] = []
    for s in materialized:
        if str(s.get("trust_tier") or "").strip().lower() != "receipt_verified":
            continue
        has_explicit_sha = "falsifying_receipt_sha256" in s and s["falsifying_receipt_sha256"] is not None
        if has_explicit_sha and not _is_valid_sha256_digest(s["falsifying_receipt_sha256"]):
            invalid_receipt_ids.append(_extract_scar_id(s))
            continue
        if _has_invalid_receipt_sha256(s):
            state = str(s.get("antibody_state") or "").strip().lower()
            status = str(s.get("status") or "").strip().lower()
            if (
                s.get("quarantined") is True
                or status in ("superseded", "quarantined", "expired", "hardened_by_test")
                or state in ("superseded", "expired", "hardened_by_test")
                or _is_nonempty_str(s.get("superseded_by"))
                or _is_nonempty_str(s.get("invalid_at"))
            ):
                continue
            raw_vt = s.get("valid_to") or s.get("expires_utc")
            if _is_nonempty_str(raw_vt):
                vt_dt = _parse_iso_utc(raw_vt)
                if vt_dt is not None and vt_dt <= now_dt:
                    continue
            firing = int(s.get("firing_count") or 0)
            overrides = int(s.get("override_count") or 0)
            if firing >= TREG_MIN_FIRINGS and (overrides / firing) > TREG_MAX_OVERRIDE_RATIO:
                continue
            invalid_receipt_ids.append(_extract_scar_id(s))

    active: list[dict[str, Any]] = [
        s for s in materialized if _is_active_verified_scar(s, now_dt=now_dt)
    ]

    evicted_ids: list[str] = []
    if len(active) > cap:
        protected = [
            s for s in active
            if str(s.get("severity") or "").upper() == "P0" and int(s.get("prevented_count") or 0) > 0
        ]
        non_protected = [
            s for s in active
            if not (str(s.get("severity") or "").upper() == "P0" and int(s.get("prevented_count") or 0) > 0)
        ]
        non_protected.sort(key=lambda s: (_scar_utility(s, now_dt=now_dt), _scar_sort_key(s)))
        protected.sort(key=lambda s: (_scar_utility(s, now_dt=now_dt), _scar_sort_key(s)))
        evict_count = len(active) - cap
        evict_pool = non_protected + protected
        evicted = evict_pool[:evict_count]
        evicted_set = {_extract_scar_id(s) for s in evicted}
        evicted_ids = [_extract_scar_id(s) for s in evicted]
        active = [s for s in active if _extract_scar_id(s) not in evicted_set]
        for eid in evicted_ids:
            _append_lifecycle_event_unlocked(
                gy_path,
                event_kind="expire",
                target_id=eid,
                prefix="exp",
                fields={
                    "expiry_condition": "cap_200_eviction",
                    "valid_to": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
                require_exists=False,
            )

    scars_map: dict[str, dict[str, Any]] = {}
    by_tool: dict[str, list[str]] = {}
    by_glob_prefix: dict[str, list[str]] = {}
    by_token: dict[str, list[str]] = {}
    regex_candidates: list[dict[str, str]] = []

    for scar in active:
        sid = _extract_scar_id(scar)
        tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), dict) else {}
        cmd_regex = str(tm.get("command_regex") or "").strip()
        advice = _truncate_text(
            str(
                scar.get("antibody_advice")
                or scar.get("do_instead")
                or scar.get("advice")
                or scar.get("symptom_pattern")
                or scar.get("summary")
                or ""
            ),
            MAX_ANTIBODY_ADVICE_CHARS,
        )
        scars_map[sid] = {
            "severity": str(scar.get("severity") or "P1").upper(),
            "source": str(scar.get("source") or "manual").lower(),
            "advice": advice,
            "antibody_advice": advice,
            "cmd_regex": cmd_regex,
            "regex": cmd_regex,
            "prevented_count": int(scar.get("prevented_count") or 0),
            "hit_count": int(scar.get("hit_count") or 0),
        }
        for tool in tm.get("tools") or ():
            if isinstance(tool, str) and tool.strip():
                tkey = tool.strip().lower()
                by_tool.setdefault(tkey, []).append(sid)
        globs = tm.get("file_globs") or scar.get("owned_globs") or ()
        for g in globs:
            if isinstance(g, str) and g.strip():
                pkey = _glob_prefix_key(g)
                if pkey:
                    by_glob_prefix.setdefault(pkey, []).append(sid)
        for tok in _extract_tokens(scar):
            by_token.setdefault(tok, []).append(sid)
        if cmd_regex:
            regex_candidates.append({"scar_id": sid, "cmd_regex": cmd_regex, "regex": cmd_regex})

    for m in (by_tool, by_glob_prefix, by_token):
        for k in list(m.keys()):
            m[k] = sorted(set(m[k]))

    build_ms = (time.perf_counter() - t0) * 1000.0
    index_obj: dict[str, Any] = {
        "schema_version": GRAVEYARD_INDEX_SCHEMA_VERSION,
        "source_jsonl_sha256": _sha256_file(gy_path),
        "built_utc": _utc_now_iso(),
        "active_count": len(scars_map),
        "max_active_cap": cap,
        "build_ms": round(build_ms, 3),
        "evicted_ids": evicted_ids,
        "invalid_receipt_ids": sorted(set(invalid_receipt_ids)),
        "scars": scars_map,
        "by_tool": dict(sorted(by_tool.items())),
        "by_glob_prefix": dict(sorted(by_glob_prefix.items())),
        "by_token": dict(sorted(by_token.items())),
        "regex_candidates": regex_candidates,
    }
    _atomic_write_json(idx_path, index_obj, indent=2)

    if assert_under_ms is not None and build_ms > float(assert_under_ms):
        raise TimeoutError(f"Index compile took {build_ms:.2f}ms > {assert_under_ms}ms")
    return index_obj


def compile_graveyard_index(
    repo_root: str | pathlib.Path,
    *,
    max_active: int = DEFAULT_MAX_ACTIVE_SCARS,
    assert_under_ms: float | None = None,
    graveyard_path: str | pathlib.Path | None = None,
    index_path: str | pathlib.Path | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Atomically compile active-only `.ops/graveyard_scars_index.json` (`<10ms`, `<200` active cap)."""
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    idx_path = resolve_graveyard_index_path(repo_root, index_path=index_path)
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            return _compile_graveyard_index_unlocked(
                gy_path,
                idx_path,
                max_active=max_active,
                assert_under_ms=assert_under_ms,
                now_utc=now_utc,
            )


# ---------------------------------------------------------------------------
# Central Tolerance, Compaction, Migration & Cross-Organ Promoter
# ---------------------------------------------------------------------------

def _trace_matches_scar(scar_record: dict[str, Any], trace: Any) -> bool:
    tm = scar_record.get("trigger_matcher") if isinstance(scar_record.get("trigger_matcher"), dict) else {}
    tools = [str(t).strip().lower() for t in (tm.get("tools") or ()) if str(t).strip()]
    globs = [str(g).strip() for g in (tm.get("file_globs") or scar_record.get("owned_globs") or ()) if str(g).strip()]
    cmd_regex = str(tm.get("command_regex") or "").strip()
    symbols = [str(s).strip().lower() for s in (tm.get("symbols") or ()) if str(s).strip()]

    if not tools and not globs and not cmd_regex and not symbols:
        return False

    if isinstance(trace, dict):
        t_tool = str(trace.get("tool_name") or trace.get("tool") or "").strip().lower()
        t_cmd = str(trace.get("command_skeleton") or trace.get("command") or trace.get("cmd") or "")
        t_path = str(trace.get("target_path_rel") or trace.get("path") or trace.get("file") or "")
        t_text = json.dumps(trace, ensure_ascii=False).lower()
    else:
        t_tool = ""
        t_cmd = str(trace or "")
        t_path = ""
        t_text = t_cmd.lower()

    if tools and t_tool and t_tool not in tools:
        return False
    if cmd_regex:
        try:
            if not re.search(cmd_regex, t_cmd or t_text, re.IGNORECASE):
                return False
        except re.error:
            if cmd_regex.lower() not in (t_cmd or t_text).lower():
                return False
        return True
    if globs and t_path:
        norm_p = t_path.replace("\\", "/").lower()
        for g in globs:
            try:
                if _globs_may_overlap(g, norm_p):
                    return True
            except ValueError:
                if g.lower() in norm_p:
                    return True
    if symbols:
        if any(sym in t_text for sym in symbols):
            return True
    return False


def check_self_corpus_tolerance(
    scar_record: dict[str, Any],
    clean_traces: Sequence[Any],
    *,
    max_alpha_fp: float = 0.01,
) -> dict[str, Any]:
    """Evaluate false-positive rate of a candidate scar against clean traces."""
    traces = list(clean_traces or ())
    total = len(traces)
    matched_indices: list[int] = []
    for idx, trace in enumerate(traces):
        if _trace_matches_scar(scar_record, trace):
            matched_indices.append(idx)
    fp_count = len(matched_indices)
    alpha_fp = (fp_count / total) if total > 0 else 0.0
    accepted = alpha_fp <= float(max_alpha_fp)
    return {
        "accepted": accepted,
        "fp_count": fp_count,
        "total_traces": total,
        "alpha_fp": alpha_fp,
        "max_alpha_fp": float(max_alpha_fp),
        "matched_trace_indices": matched_indices,
    }


def compact_graveyard(
    repo_root: str | pathlib.Path,
    *,
    graveyard_path: str | pathlib.Path | None = None,
    index_path: str | pathlib.Path | None = None,
    archive_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Fold append-only events into a compact snapshot, archiving the prior JSONL."""
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    idx_path = resolve_graveyard_index_path(repo_root, index_path=index_path)
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            raw_records = _load_graveyard_records(gy_path)
            materialized = _materialize_graveyard_scars(gy_path)
            archive_path_str = ""
            if gy_path.is_file() and raw_records:
                arch_dir = pathlib.Path(archive_dir).resolve() if archive_dir else gy_path.parent
                arch_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
                arch_path = arch_dir / f"graveyard.archive.{stamp}.jsonl"
                _atomic_write_bytes(arch_path, gy_path.read_bytes())
                archive_path_str = str(arch_path)
            lines = [json.dumps(s, ensure_ascii=False, separators=(",", ":")) for s in materialized]
            _atomic_write_text(gy_path, ("\n".join(lines) + "\n") if lines else "")
            idx = _compile_graveyard_index_unlocked(gy_path, idx_path)
            return {
                "before_lines": len(raw_records),
                "after_lines": len(materialized),
                "archive_path": archive_path_str,
                "active_count": idx["active_count"],
                "graveyard_path": str(gy_path),
                "index_path": str(idx_path),
            }


def migrate_graveyard(
    repo_root: str | pathlib.Path,
    *,
    to_version: str = "2.0",
    graveyard_path: str | pathlib.Path | None = None,
    index_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Losslessly migrate `.ops/graveyard.jsonl` records via `MIGRATORS` and rebuild the index."""
    target_ver = str(to_version or "2.0").strip()
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    idx_path = resolve_graveyard_index_path(repo_root, index_path=index_path)
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            raw_records = _load_graveyard_records(gy_path)
            migrated: list[dict[str, Any]] = []
            migrated_count = 0
            already_current = 0
            for rec in raw_records:
                cur_ver = str(rec.get("schema_version") or "1.0").strip()
                if cur_ver == target_ver:
                    migrated.append(rec)
                    already_current += 1
                    continue
                edge = f"{cur_ver}->{target_ver}"
                fn = MIGRATORS.get(edge)
                if fn is None:
                    raise ValueError(f"Unsupported graveyard migration path: {edge!r}")
                migrated.append(fn(rec))
                migrated_count += 1
            lines = [json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in migrated]
            _atomic_write_text(gy_path, ("\n".join(lines) + "\n") if lines else "")
            idx = _compile_graveyard_index_unlocked(gy_path, idx_path)
            return {
                "schema_version": target_ver,
                "migrated_count": migrated_count,
                "already_current_count": already_current,
                "total_records": len(migrated),
                "active_count": idx["active_count"],
                "graveyard_path": str(gy_path),
                "index_path": str(idx_path),
            }


def _read_jsonl_safe(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except (json.JSONDecodeError, ValueError):
            continue
    return out


def promote_candidates(
    repo_root: str | pathlib.Path,
    *,
    min_recurrence: int = 2,
    use_jev: bool = False,
    clean_traces: Sequence[Any] | None = None,
    max_alpha_fp: float = 0.01,
    graveyard_path: str | pathlib.Path | None = None,
    index_path: str | pathlib.Path | None = None,
    candidates_path: str | pathlib.Path | None = None,
    events_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Promote recurring friction candidates and `smartscript.deopt_bailout` events to active scars."""
    root = pathlib.Path(repo_root).resolve()
    gy_path = resolve_graveyard_path(root, graveyard_path=graveyard_path)
    idx_path = resolve_graveyard_index_path(root, index_path=index_path)
    ops_root = config_loader.resolve_ops_root(root)
    cand_path = (
        pathlib.Path(candidates_path).resolve()
        if candidates_path is not None
        else ops_root / "runtime" / "friction_candidates.jsonl"
    )
    ev_path = (
        pathlib.Path(events_path).resolve()
        if events_path is not None
        else ops_root / "rsi" / "events.jsonl"
    )

    jev_used = False
    if use_jev:
        # Fail closed to deterministic logic when Jev is unavailable (zero Claude/Codex API calls).
        jev_used = False

    grouped: dict[str, dict[str, Any]] = {}

    # 1. Read friction_candidates.jsonl
    for rec in _read_jsonl_safe(cand_path):
        source = str(rec.get("source") or "tool_failure").strip().lower()
        if source not in VALID_GRAVEYARD_SOURCES:
            source = "tool_failure"
        symptom = str(
            rec.get("symptom_pattern")
            or rec.get("error_message_redacted")
            or rec.get("error_type")
            or rec.get("signature")
            or rec.get("summary")
            or ""
        ).strip()
        if not symptom:
            continue
        tool = str(rec.get("tool_name") or rec.get("tool") or "").strip()
        tools = [tool] if tool else (list(rec.get("tools") or []) if isinstance(rec.get("tools"), list) else [])
        raw_globs = rec.get("file_globs") or rec.get("owned_globs") or []
        if not raw_globs and _is_nonempty_str(rec.get("target_path_rel")):
            raw_globs = [str(rec["target_path_rel"]).strip()]
        globs = [g for g in raw_globs if isinstance(g, str) and g.strip()] if isinstance(raw_globs, list) else []
        symbols = [s for s in (rec.get("symbols") or []) if isinstance(s, str) and s.strip()]
        if _is_nonempty_str(rec.get("error_type")):
            symbols.append(str(rec["error_type"]).strip())
        fp = str(rec.get("fingerprint") or "").strip() or compute_scar_fingerprint(
            source, symptom, globs, tools, symbols
        )
        severity = str(rec.get("severity") or ("P1" if rec.get("hook_decision") == "deny" else "P2")).strip().upper()
        if severity not in VALID_SEVERITIES:
            severity = "P2"
        receipt = rec.get("falsifying_receipt") or f"friction_candidate:{fp[:19]}"
        advice = str(rec.get("antibody_advice") or rec.get("do_instead") or f"Avoid repeating: {symptom}").strip()
        cmd_regex = str(rec.get("command_regex") or "").strip()
        bucket = grouped.get(fp)
        if bucket is None:
            grouped[fp] = {
                "fingerprint": fp,
                "source": source,
                "severity": severity,
                "symptom_pattern": symptom,
                "tools": list(tools),
                "file_globs": list(globs),
                "symbols": list(symbols),
                "command_regex": cmd_regex,
                "antibody_advice": _truncate_text(advice, MAX_ANTIBODY_ADVICE_CHARS),
                "falsifying_receipt": receipt,
                "recurrence": int(rec.get("recurrence") or 1),
                "mast_code": str(rec.get("mast_code") or "").strip(),
            }
        else:
            bucket["recurrence"] += int(rec.get("recurrence") or 1)
            if SEVERITY_WEIGHTS.get(severity, 0) > SEVERITY_WEIGHTS.get(bucket["severity"], 0):
                bucket["severity"] = severity

    # 2. Read .ops/rsi/events.jsonl for smartscript.deopt_bailout
    for rec in _read_jsonl_safe(ev_path):
        if str(rec.get("event") or "").strip() != "smartscript.deopt_bailout":
            continue
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        skill_id = str(payload.get("skill_id") or rec.get("skill_id") or "unknown-skill").strip()
        deopt_code = str(payload.get("deopt_code") or rec.get("deopt_code") or "DEOPT_BAILOUT").strip()
        failed_assertion = str(payload.get("failed_assertion") or rec.get("failed_assertion") or "").strip()
        stderr_excerpt = str(payload.get("stderr_excerpt") or rec.get("stderr_excerpt") or "").strip()
        receipt = (
            payload.get("falsifying_receipt")
            or rec.get("falsifying_receipt")
            or f"deopt://{skill_id}/{deopt_code}"
        )
        symptom_parts = [f"SmartScript {skill_id} deopt ({deopt_code})"]
        if failed_assertion:
            symptom_parts.append(failed_assertion)
        elif stderr_excerpt:
            symptom_parts.append(_truncate_text(stderr_excerpt, 120))
        symptom = ": ".join(symptom_parts)
        symbols = [skill_id, deopt_code]
        tools = ["run_command"]
        globs: list[str] = [f".ops/smartscripts/{skill_id}/**"]
        fp = compute_scar_fingerprint("deopt_bailout", symptom, globs, tools, symbols)
        advice = _truncate_text(
            f"Verify inputs/postconditions for SmartScript {skill_id} before running; fall back to System-2.",
            MAX_ANTIBODY_ADVICE_CHARS,
        )
        bucket = grouped.get(fp)
        if bucket is None:
            grouped[fp] = {
                "fingerprint": fp,
                "source": "deopt_bailout",
                "severity": "P1",
                "symptom_pattern": symptom,
                "tools": tools,
                "file_globs": globs,
                "symbols": symbols,
                "command_regex": "",
                "antibody_advice": advice,
                "falsifying_receipt": receipt,
                "recurrence": 1,
                "mast_code": "MAST-SS-DEOPT",
            }
        else:
            bucket["recurrence"] += 1

    promoted_ids: list[str] = []
    hit_ids: list[str] = []
    rejected_by_tolerance: list[dict[str, Any]] = []
    skipped_below_threshold = 0

    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            existing = _materialize_graveyard_scars(gy_path)
            existing_by_fp: dict[str, str] = {}
            for s in existing:
                sfp = str(s.get("fingerprint") or "").strip()
                if sfp:
                    existing_by_fp[sfp] = _extract_scar_id(s)

            for fp, cand in grouped.items():
                if fp in existing_by_fp:
                    sid = existing_by_fp[fp]
                    _append_lifecycle_event_unlocked(
                        gy_path,
                        event_kind="hit",
                        target_id=sid,
                        prefix="hit",
                        fields={"last_seen_utc": _utc_now_iso(), "reason": "candidate_recurrence"},
                        require_exists=False,
                    )
                    hit_ids.append(sid)
                    continue

                is_deopt = cand["source"] == "deopt_bailout"
                is_high_sev = cand["severity"] in ("P0", "P1")
                eff_threshold = 1 if is_deopt else int(min_recurrence)
                if cand["recurrence"] < eff_threshold and not is_high_sev:
                    skipped_below_threshold += 1
                    continue

                tm = {
                    "tools": cand["tools"],
                    "command_regex": cand["command_regex"],
                    "file_globs": cand["file_globs"],
                    "symbols": cand["symbols"],
                }
                if clean_traces is not None:
                    tol = check_self_corpus_tolerance(
                        {"trigger_matcher": tm},
                        clean_traces,
                        max_alpha_fp=max_alpha_fp,
                    )
                    if not tol["accepted"]:
                        rejected_by_tolerance.append({"fingerprint": fp, **tol})
                        continue

                new_scar = _record_graveyard_scar_unlocked(
                    gy_path,
                    summary=cand["symptom_pattern"],
                    symptom_pattern=cand["symptom_pattern"],
                    source=cand["source"],
                    severity=cand["severity"],
                    antibody_state="active",
                    antibody_advice=cand["antibody_advice"],
                    trigger_matcher=tm,
                    owned_globs=cand["file_globs"],
                    tags=cand["symbols"],
                    trust_tier="receipt_verified",
                    falsifying_receipt=cand["falsifying_receipt"],
                    hit_count=cand["recurrence"],
                    mast_code=cand["mast_code"],
                    fingerprint=fp,
                )
                promoted_ids.append(new_scar["scar_id"])
                existing_by_fp[fp] = new_scar["scar_id"]

            idx = _compile_graveyard_index_unlocked(gy_path, idx_path)

    return {
        "promoted_ids": promoted_ids,
        "promoted_count": len(promoted_ids),
        "hit_ids": hit_ids,
        "rejected_by_tolerance": rejected_by_tolerance,
        "skipped_below_threshold": skipped_below_threshold,
        "jev_used": jev_used,
        "active_count": idx["active_count"],
        "index_path": str(idx_path),
    }


# ---------------------------------------------------------------------------
# Query & Launch Brief Injection
# ---------------------------------------------------------------------------

def _scar_match_score(
    scar: dict[str, Any],
    *,
    query_globs: list[str],
    query_tags: set[str],
) -> tuple[bool, int]:
    if not query_globs and not query_tags:
        return True, 0

    glob_hits = 0
    if query_globs:
        tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), dict) else {}
        raw_scar_globs = scar.get("owned_globs") or tm.get("file_globs")
        if isinstance(raw_scar_globs, list):
            for sg in raw_scar_globs:
                if not isinstance(sg, str) or not sg.strip():
                    continue
                try:
                    if any(_globs_may_overlap(sg, qg) for qg in query_globs):
                        glob_hits += 1
                except ValueError:
                    continue

    tag_hits = 0
    if query_tags:
        tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), dict) else {}
        raw_scar_tags: list[str] = []
        if isinstance(scar.get("tags"), list):
            raw_scar_tags.extend(str(t) for t in scar["tags"] if isinstance(t, str))
        if isinstance(tm.get("symbols"), list):
            raw_scar_tags.extend(str(t) for t in tm["symbols"] if isinstance(t, str))
        scar_tags = {t.strip().lower() for t in raw_scar_tags if t.strip()}
        tag_hits = len(scar_tags & query_tags)

    matched = (glob_hits > 0) or (tag_hits > 0)
    return matched, (glob_hits * 2) + tag_hits


def query_active_scars(
    repo_root: str | pathlib.Path,
    owned_globs: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    limit: int = DEFAULT_MAX_INJECTED_SCARS,
    *,
    now_utc: str | None = None,
    graveyard_path: str | pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    """Return active, receipt_verified scars matching `owned_globs` or `tags` (newest/best first)."""
    if _is_nonempty_str(now_utc):
        now_dt = _parse_iso_utc(now_utc)
        if now_dt is None:
            raise ValueError(f"Invalid `now_utc` timestamp: {now_utc!r}")
    else:
        now_dt = datetime.now(timezone.utc)

    if limit <= 0:
        return []

    query_globs = _clean_owned_globs(owned_globs)
    query_tags = {t.lower() for t in _clean_tags(tags)}
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    if not gy_path.is_file():
        return []

    ranked: list[tuple[tuple[int, float, int, int, str], dict[str, Any]]] = []
    for scar in _materialize_graveyard_scars(gy_path, now_dt=now_dt):
        if not _is_active_verified_scar(scar, now_dt=now_dt):
            continue
        matched, score = _scar_match_score(scar, query_globs=query_globs, query_tags=query_tags)
        if not matched:
            continue
        vf_ts, ns, seq, sid = _scar_sort_key(scar)
        ranked.append(((score, vf_ts, ns, seq, sid), scar))

    ranked.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in ranked[: int(limit)]]


def _format_receipt_preview(receipt: Any, max_len: int = 90) -> str:
    if isinstance(receipt, list):
        joined = "; ".join(str(x).strip() for x in receipt if isinstance(x, str) and str(x).strip())
        return _truncate_text(joined, max_len)
    return _truncate_text(str(receipt or ""), max_len)


def format_scars_for_launch(
    repo_root: str | pathlib.Path,
    owned_globs: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    max_scars: int = DEFAULT_MAX_INJECTED_SCARS,
    max_chars: int = DEFAULT_MAX_INJECTED_CHARS,
    *,
    graveyard_path: str | pathlib.Path | None = None,
) -> str:
    """Render `<= 3` active receipt-verified scars strictly `< max_chars` (default `< 800`) for launch briefs."""
    eff_max_scars = max(0, min(int(max_scars), DEFAULT_MAX_INJECTED_SCARS))
    eff_max_chars = int(max_chars)
    if eff_max_scars == 0 or eff_max_chars <= 1:
        return ""

    scars = query_active_scars(
        repo_root,
        owned_globs=owned_globs,
        tags=tags,
        limit=eff_max_scars,
        graveyard_path=graveyard_path,
    )
    if not scars:
        return ""

    budget = eff_max_chars - 1
    header = "## Relevant Graveyard Scars (receipt_verified)"
    if len(header) >= budget:
        return ""

    lines: list[str] = [header]
    used = len(header)
    per_scar_cap = max(1, (budget - used) // len(scars) - 1)

    for idx, scar in enumerate(scars):
        remaining = budget - used - 1
        if remaining < 16:
            break
        left = len(scars) - idx
        sid = _collapse_ws(_extract_scar_id(scar) or "scar")
        receipt_src = scar.get("falsifying_receipt") or scar.get("falsified_by") or ""
        receipt_str = _format_receipt_preview(receipt_src, max_len=80)
        do_instead = _collapse_ws(str(scar.get("do_instead") or scar.get("antibody_advice") or ""))
        prefix = f"- [{sid}] "
        suffix_parts: list[str] = []
        if do_instead:
            suffix_parts.append(f"Do instead: {_truncate_text(do_instead, 80)}")
        if receipt_str:
            suffix_parts.append(f"Receipt: {receipt_str}")
        suffix = f" ({'; '.join(suffix_parts)})" if suffix_parts else ""

        if left == 1:
            line_limit = remaining
        else:
            line_limit = min(remaining, max(per_scar_cap, (remaining - (left - 1)) // left))
        summary_text = str(scar.get("summary") or scar.get("symptom_pattern") or "")
        summary_budget = line_limit - len(prefix) - len(suffix)
        if summary_budget >= 20:
            line = prefix + _truncate_text(summary_text, summary_budget) + suffix
        else:
            core_budget = line_limit - len(prefix)
            if core_budget < 8:
                break
            line = prefix + _truncate_text(summary_text, core_budget)

        if used + 1 + len(line) > budget:
            fit = remaining - len(prefix)
            if fit < 8:
                break
            line = prefix + _truncate_text(summary_text, fit)
        lines.append(line)
        used += 1 + len(line)

    if len(lines) == 1:
        return ""
    out = "\n".join(lines)
    if len(out) >= eff_max_chars:
        out = out[: eff_max_chars - 1].rstrip()
    return out


# ---------------------------------------------------------------------------
# Consolidated Read-Only Recall (from scripts/graveyard_recall.py)
# ---------------------------------------------------------------------------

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


def _entry_id(entry: dict[str, Any]) -> str:
    for key in ("id", "scar_id", "target_id", "entry_id"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "unknown"


def _entry_text_blob(entry: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in (
        "id",
        "scar_id",
        "title",
        "summary",
        "symptom_pattern",
        "claim",
        "hypothesis",
        "reason",
        "failure_mode",
        "lesson",
        "fix",
        "falsifying_receipt",
        "receipt",
        "tags",
        "topics",
        "keywords",
        "paths",
        "files",
        "file",
        "path",
        "module",
        "component",
        "owned_globs",
    ):
        val = entry.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
        elif isinstance(val, list):
            parts.extend(str(item) for item in val if item is not None)
    tm = entry.get("trigger_matcher")
    if isinstance(tm, dict):
        for k in ("file_globs", "symbols", "tools", "command_regex"):
            v = tm.get(k)
            if isinstance(v, str) and v:
                parts.append(v)
            elif isinstance(v, list):
                parts.extend(str(item) for item in v if item is not None)
    return " ".join(parts).lower()


def _entry_paths(entry: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in ("paths", "files", "touched_paths", "affected_paths", "owned_globs"):
        val = entry.get(key)
        if isinstance(val, list):
            found.extend(str(item).strip() for item in val if str(item).strip())
        elif isinstance(val, str) and val.strip():
            found.append(val.strip())
    tm = entry.get("trigger_matcher")
    if isinstance(tm, dict) and isinstance(tm.get("file_globs"), list):
        found.extend(str(item).strip() for item in tm["file_globs"] if str(item).strip())
    for key in ("path", "file", "source_file"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            found.append(val.strip())
    return found


def _matches_path_query(entry: dict[str, Any], queries: Sequence[str]) -> bool:
    if not queries:
        return True
    candidate_paths = _entry_paths(entry)
    blob = _entry_text_blob(entry)
    for raw_q in queries:
        q = raw_q.strip()
        if not q:
            continue
        q_norm = q.replace("\\", "/")
        q_low = q_norm.lower()
        for cand in candidate_paths:
            cand_norm = cand.replace("\\", "/")
            cand_low = cand_norm.lower()
            if q_low in cand_low or fnmatch.fnmatch(cand_low, q_low) or fnmatch.fnmatch(cand_norm, q_norm):
                return True
        if q_low in blob:
            return True
    return False


def _matches_keyword_query(entry: dict[str, Any], keywords: Sequence[str]) -> bool:
    if not keywords:
        return True
    blob = _entry_text_blob(entry)
    for raw_kw in keywords:
        kw = raw_kw.strip().lower()
        if kw and kw in blob:
            return True
    return False


def _matches_filters(
    entry: dict[str, Any],
    paths: Sequence[str],
    keywords: Sequence[str],
) -> bool:
    has_paths = any(p.strip() for p in paths)
    has_keywords = any(k.strip() for k in keywords)
    if not has_paths and not has_keywords:
        return True
    return _matches_path_query(entry, paths if has_paths else ()) and _matches_keyword_query(
        entry, keywords if has_keywords else ()
    )


def load_graveyard_entries(
    path: pathlib.Path | str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Load graveyard JSONL records and materialize lifecycle events in memory (never mutates disk)."""
    p = pathlib.Path(path)
    warnings: list[str] = []
    if not p.is_file():
        return ([], [f"missing graveyard file: {path}"])

    records: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    corrupt_count = 0

    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    corrupt_count += 1
                    continue
                if not isinstance(obj, dict):
                    corrupt_count += 1
                    continue

                event_type = str(obj.get("event") or obj.get("type") or "").strip().lower()
                if event_type in ("supersede", "superseded"):
                    target_id = str(obj.get("target_id") or "").strip()
                    if target_id and target_id in by_id:
                        target = by_id[target_id]
                        target["status"] = "superseded"
                        target["antibody_state"] = "superseded"
                        if _non_empty(obj.get("superseded_by")):
                            target["superseded_by"] = obj.get("superseded_by")
                        elif _non_empty(obj.get("by")):
                            target["superseded_by"] = obj.get("by")
                        else:
                            target["superseded_by"] = f"event@{line_no}"
                    continue

                if event_type in ("quarantine", "quarantined"):
                    target_id = str(obj.get("target_id") or "").strip()
                    if target_id and target_id in by_id:
                        target = by_id[target_id]
                        target["quarantined"] = True
                        target["status"] = "quarantined"
                        target["antibody_state"] = "expired"
                        if _non_empty(obj.get("reason")):
                            target["quarantine_reason"] = obj.get("reason")
                    continue

                if event_type == "harden":
                    target_id = str(obj.get("target_id") or "").strip()
                    if target_id and target_id in by_id:
                        target = by_id[target_id]
                        target["status"] = "hardened_by_test"
                        target["antibody_state"] = "hardened_by_test"
                        if _non_empty(obj.get("repro_test_path")):
                            target["repro_test_path"] = obj.get("repro_test_path")
                    continue

                if event_type == "expire":
                    target_id = str(obj.get("target_id") or "").strip()
                    if target_id and target_id in by_id:
                        target = by_id[target_id]
                        target["status"] = "expired"
                        target["antibody_state"] = "expired"
                        if _non_empty(obj.get("expiry_condition")):
                            target["expiry_condition"] = obj.get("expiry_condition")
                        if _non_empty(obj.get("valid_to")):
                            target["valid_to"] = obj.get("valid_to")
                    continue

                if event_type == "hit":
                    target_id = str(obj.get("target_id") or "").strip()
                    if target_id and target_id in by_id:
                        target = by_id[target_id]
                        target["hit_count"] = int(target.get("hit_count") or 0) + 1
                    continue

                if event_type == "prevented":
                    target_id = str(obj.get("target_id") or "").strip()
                    if target_id and target_id in by_id:
                        target = by_id[target_id]
                        target["prevented_count"] = int(target.get("prevented_count") or 0) + 1
                    continue

                entry = dict(obj)
                entry["_source_path"] = str(p)
                entry["_source_line"] = line_no
                records.append(entry)
                rec_id = _entry_id(entry)
                if rec_id != "unknown":
                    by_id[rec_id] = entry
    except OSError as exc:
        warnings.append(f"failed reading graveyard file {path}: {exc}")
        return ([], warnings)

    if corrupt_count:
        warnings.append(f"skipped {corrupt_count} corrupt/non-dict line(s) in {path}")
    return (records, warnings)


def load_astra_scars(
    paths: Sequence[pathlib.Path | str],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Load optional Astra scar packs from `.jsonl` or `.json` files."""
    scars: list[dict[str, Any]] = []
    warnings: list[str] = []

    for raw_path in paths:
        p = pathlib.Path(raw_path)
        if not p.is_file():
            warnings.append(f"missing scar pack: {raw_path}")
            continue

        suffix = p.suffix.lower()
        corrupt_count = 0

        try:
            if suffix == ".jsonl":
                with p.open("r", encoding="utf-8", errors="replace") as fh:
                    for line_no, raw_line in enumerate(fh, start=1):
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except (json.JSONDecodeError, ValueError):
                            corrupt_count += 1
                            continue
                        if not isinstance(obj, dict):
                            corrupt_count += 1
                            continue
                        rec = dict(obj)
                        rec["_source_path"] = str(p)
                        rec["_source_line"] = line_no
                        scars.append(rec)
            else:
                text = p.read_text(encoding="utf-8", errors="replace")
                try:
                    payload = json.loads(text)
                except (json.JSONDecodeError, ValueError):
                    warnings.append(f"corrupt JSON in scar pack: {raw_path}")
                    continue

                items: list[Any] | None = None
                if isinstance(payload, list):
                    items = payload
                elif isinstance(payload, dict):
                    if isinstance(payload.get("scars"), list):
                        items = payload["scars"]
                    elif isinstance(payload.get("records"), list):
                        items = payload["records"]
                    else:
                        corrupt_count += 1
                else:
                    corrupt_count += 1

                if items is not None:
                    for idx, item in enumerate(items):
                        if not isinstance(item, dict):
                            corrupt_count += 1
                            continue
                        rec = dict(item)
                        rec["_source_path"] = str(p)
                        rec["_source_line"] = None
                        rec["_source_index"] = idx
                        scars.append(rec)
        except OSError as exc:
            warnings.append(f"failed reading scar pack {raw_path}: {exc}")
            continue

        if corrupt_count:
            warnings.append(f"skipped {corrupt_count} corrupt/non-dict item(s) in {raw_path}")

    return (scars, warnings)


def classify_graveyard_entry(
    entry: dict[str, Any],
    *,
    now_dt: datetime | None = None,
) -> tuple[str, str]:
    """Classify a graveyard entry as `('verified', 'active')` or `('stale', reason)`."""
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    elif now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    status = str(entry.get("status") or "").strip().lower()
    state = str(entry.get("antibody_state") or "").strip().lower()
    if _non_empty(entry.get("superseded_by")) or status == "superseded" or state == "superseded":
        return ("stale", "superseded")
    if _non_empty(entry.get("invalid_at")):
        return ("stale", "invalidated")
    if entry.get("quarantined") is True or status == "quarantined":
        return ("stale", "quarantined")
    if status == "hardened_by_test" or state == "hardened_by_test":
        return ("stale", "hardened_by_test")
    if status == "expired" or state == "expired":
        return ("stale", "expired")

    expires_raw = entry.get("valid_to") or entry.get("expires_utc")
    if _non_empty(expires_raw):
        expires_dt = _parse_iso_utc(expires_raw)
        if expires_dt is not None and expires_dt < now_dt:
            return ("stale", "expired")

    if entry.get("trust_tier") != "receipt_verified" or entry.get("receipt_verified") is False:
        return ("stale", "unverified_note")
    if not _non_empty(entry.get("falsifying_receipt")):
        return ("stale", "missing_receipt")

    return ("verified", "active")


def _resolve_ops_runtime_dir(
    repo_root: pathlib.Path,
    ops_runtime_dir: pathlib.Path | str | None,
) -> pathlib.Path | None:
    if ops_runtime_dir is not None:
        raw = str(ops_runtime_dir).strip()
        return pathlib.Path(raw) if raw else None

    env_val = os.environ.get("FRACTALPUS_OPS_RUNTIME_DIR", "").strip()
    if env_val:
        return pathlib.Path(env_val)

    try:
        cfg = config_loader.resolve_paths(repo_root)
        if isinstance(cfg, dict):
            raw_dir = cfg.get("ops_runtime_dir")
            if isinstance(raw_dir, str) and raw_dir.strip():
                return pathlib.Path(raw_dir.strip())
    except Exception:
        return None
    return None


def discover_graveyard_paths(
    repo_root: pathlib.Path | str,
    *,
    ops_runtime_dir: pathlib.Path | str | None = None,
    home_dir: pathlib.Path | str | None = None,
) -> list[pathlib.Path]:
    """Return canonical ordered, deduplicated candidate graveyard JSONL paths."""
    root = pathlib.Path(repo_root)
    runtime_dir = _resolve_ops_runtime_dir(root, ops_runtime_dir)
    home = pathlib.Path(home_dir) if home_dir is not None else pathlib.Path.home()

    raw_candidates: list[pathlib.Path] = [
        config_loader.resolve_ops_root(root) / "graveyard.jsonl",
        root / GRAVEYARD_JSONL_RELPATH,
    ]
    if runtime_dir is not None and str(runtime_dir).strip():
        raw_candidates.append(runtime_dir / GRAVEYARD_JSONL_RELPATH)
        raw_candidates.append(runtime_dir / "graveyard.jsonl")
    raw_candidates.append(home / ".config" / "fractalpus" / "graveyard.jsonl")

    seen: set[str] = set()
    ordered: list[pathlib.Path] = []
    for candidate in raw_candidates:
        key = str(candidate.resolve())
        if key in seen:
            continue
        seen.add(key)
        ordered.append(candidate)
    return ordered


def seed_graveyard_entry(
    entry: dict[str, Any],
    path: pathlib.Path | str | None = None,
    *,
    repo_root: pathlib.Path | str = ".",
) -> bool:
    """Idempotently append a graveyard entry if its ID is not already present."""
    if not isinstance(entry, dict):
        raise ValueError("graveyard entry must be a dict")
    rec_id = _entry_id(entry)
    if rec_id == "unknown":
        raise ValueError("graveyard entry must have a non-empty id/scar_id/target_id/entry_id")

    target = (
        pathlib.Path(path)
        if path is not None
        else config_loader.resolve_ops_root(repo_root) / "graveyard.jsonl"
    )
    if target.is_file():
        existing, _ = load_graveyard_entries(target)
        if any(_entry_id(item) == rec_id for item in existing):
            return False

    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    return True


def query_graveyard_recall(
    repo_root: pathlib.Path | str,
    *,
    paths: Sequence[str] = (),
    keywords: Sequence[str] = (),
    graveyard_path: pathlib.Path | str | None = None,
    ops_runtime_dir: pathlib.Path | str | None = None,
    scar_paths: Sequence[pathlib.Path | str] = (),
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Run a pure read-only recall query across graveyard and Astra scar packs."""
    root = pathlib.Path(repo_root)
    now_dt = _parse_iso_utc(now_utc) if now_utc else datetime.now(timezone.utc)

    warnings: list[str] = []
    sources_checked: list[str] = []
    gy_entries: list[dict[str, Any]] = []

    if graveyard_path is not None:
        gy_path = pathlib.Path(graveyard_path)
        sources_checked.append(str(gy_path))
        gy_entries, gy_warnings = load_graveyard_entries(gy_path)
        warnings.extend(gy_warnings)
    else:
        candidates = discover_graveyard_paths(root, ops_runtime_dir=ops_runtime_dir)
        sources_checked.extend(str(p) for p in candidates)
        existing_candidates = [p for p in candidates if p.is_file()]
        if not existing_candidates:
            warnings.append(
                f"missing graveyard file: {config_loader.resolve_ops_root(root) / 'graveyard.jsonl'}"
            )
        else:
            seen_ids: set[str] = set()
            for candidate in existing_candidates:
                loaded, cand_warnings = load_graveyard_entries(candidate)
                warnings.extend(cand_warnings)
                for entry in loaded:
                    rec_id = _entry_id(entry)
                    if rec_id != "unknown":
                        if rec_id in seen_ids:
                            continue
                        seen_ids.add(rec_id)
                    gy_entries.append(entry)

    verified_dead_ends: list[dict[str, Any]] = []
    stale_entries: list[dict[str, Any]] = []

    for entry in gy_entries:
        if not _matches_filters(entry, paths, keywords):
            continue
        bucket, reason = classify_graveyard_entry(entry, now_dt=now_dt)
        if bucket == "verified":
            verified_dead_ends.append(entry)
        else:
            stale_copy = dict(entry)
            stale_copy["_stale_reason"] = reason
            stale_entries.append(stale_copy)

    for sp in scar_paths:
        sources_checked.append(str(pathlib.Path(sp)))
    raw_scars, scar_warnings = load_astra_scars(scar_paths)
    warnings.extend(scar_warnings)

    astra_scars = [s for s in raw_scars if _matches_filters(s, paths, keywords)]

    return {
        "verified_dead_ends": verified_dead_ends,
        "stale_entries": stale_entries,
        "astra_scars": astra_scars,
        "warnings": warnings,
        "sources_checked": sources_checked,
    }


def _format_citation(entry: dict[str, Any]) -> str:
    src = str(entry.get("_source_path") or "unknown")
    line = entry.get("_source_line")
    idx = entry.get("_source_index")
    rec_id = _entry_id(entry)
    if isinstance(line, int):
        loc = f"{src}:{line}"
    elif isinstance(idx, int):
        loc = f"{src}[{idx}]"
    else:
        loc = src
    return f"[cite: {loc} id={rec_id}]"


def _format_item_text(entry: dict[str, Any], *, stale_reason: str | None = None) -> str:
    summary = (
        entry.get("summary")
        or entry.get("symptom_pattern")
        or entry.get("title")
        or entry.get("claim")
        or entry.get("failure_mode")
        or entry.get("reason")
        or entry.get("hypothesis")
        or ""
    )
    summary_text = " ".join(str(summary).split())
    prefix = f"[{stale_reason}] " if stale_reason else ""
    cite = _format_citation(entry)
    if summary_text:
        return f"- {prefix}{summary_text} {cite}"
    return f"- {prefix}{cite}"


def render_graveyard_recall(
    result: dict[str, Any],
    *,
    max_items: int = DEFAULT_MAX_ITEMS,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Render a `<graveyard_recall>` XML block with citations and explicit truncation."""
    verified: list[dict[str, Any]] = list(result.get("verified_dead_ends") or [])
    stale: list[dict[str, Any]] = list(result.get("stale_entries") or [])
    scars: list[dict[str, Any]] = list(result.get("astra_scars") or [])
    warnings: list[str] = list(result.get("warnings") or [])

    total_matched = len(verified) + len(stale) + len(scars)
    limit_items = max(0, int(max_items))
    limit_chars = max(0, int(max_chars))

    ordered_items: list[tuple[str, str]] = []
    for entry in verified:
        ordered_items.append(("verified_dead_ends", _format_item_text(entry)))
    for entry in stale:
        reason = str(entry.get("_stale_reason") or "stale")
        ordered_items.append(("stale_entries", _format_item_text(entry, stale_reason=reason)))
    for entry in scars:
        ordered_items.append(("astra_scars", _format_item_text(entry)))

    def _assemble(
        grouped: dict[str, list[str]],
        omitted_count: int,
        is_truncated: bool,
    ) -> str:
        trunc_str = "true" if is_truncated else "false"
        lines: list[str] = [
            f'<graveyard_recall total_matched="{total_matched}" omitted="{omitted_count}" truncated="{trunc_str}">'
        ]
        for section in ("verified_dead_ends", "stale_entries", "astra_scars"):
            items = grouped[section]
            lines.append(f"  <{section}>")
            for item in items:
                lines.append(f"    {xml_escape(item)}")
            lines.append(f"  </{section}>")
        if warnings:
            lines.append("  <warnings>")
            for w in warnings:
                lines.append(f"    - {xml_escape(str(w))}")
            lines.append("  </warnings>")
        lines.append("</graveyard_recall>")
        return "\n".join(lines)

    grouped: dict[str, list[str]] = {
        "verified_dead_ends": [],
        "stale_entries": [],
        "astra_scars": [],
    }
    included = 0
    for section, line_text in ordered_items:
        if included >= limit_items:
            break
        grouped[section].append(line_text)
        included += 1
        candidate = _assemble(grouped, total_matched - included, (total_matched - included) > 0)
        if limit_chars and len(candidate) > limit_chars:
            grouped[section].pop()
            included -= 1
            break

    omitted = max(0, total_matched - included)
    truncated = omitted > 0
    rendered = _assemble(grouped, omitted, truncated)
    if limit_chars and len(rendered) > limit_chars:
        rendered = _assemble(grouped, omitted, True)
    return rendered


def build_recall_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="graveyard_recall",
        description="Read-only graveyard and Astra scar recall helper.",
    )
    parser.add_argument("--repo-root", default=".", help="Repository root directory (default: .)")
    parser.add_argument("--graveyard-path", default=None, help="Explicit path to graveyard.jsonl.")
    parser.add_argument("--ops-runtime-dir", default=None, help="Optional runtime directory.")
    parser.add_argument("--scar-pack", action="append", default=[], help="Optional Astra scar pack.")
    parser.add_argument("--path", action="append", default=[], help="Filter by path glob or substring.")
    parser.add_argument("--keyword", action="append", default=[], help="Filter by keyword substring.")
    parser.add_argument("--max-items", type=int, default=DEFAULT_MAX_ITEMS)
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    parser.add_argument("--now-utc", default=None)
    parser.add_argument("--json", action="store_true", help="Emit raw JSON result instead of XML.")
    return parser


def recall_main(argv: list[str] | None = None) -> int:
    parser = build_recall_parser()
    args = parser.parse_args(argv)

    result = query_graveyard_recall(
        args.repo_root,
        paths=args.path,
        keywords=args.keyword,
        graveyard_path=args.graveyard_path,
        ops_runtime_dir=args.ops_runtime_dir,
        scar_paths=args.scar_pack,
        now_utc=args.now_utc,
    )

    if args.json:
        json.dump(result, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(
            render_graveyard_recall(
                result,
                max_items=args.max_items,
                max_chars=args.max_chars,
            )
            + "\n"
        )
    return 0


# ---------------------------------------------------------------------------
# Consolidated Prior-Art Consult (from scripts/prior_art_consult.py)
# ---------------------------------------------------------------------------

def normalize_keywords(raw_keywords: Iterable[str] | None) -> list[str]:
    """Normalize comma- or whitespace-separated or repeated keywords into a sorted unique list."""
    if not raw_keywords:
        return []
    seen: set[str] = set()
    for item in raw_keywords:
        if not item:
            continue
        for part in re.split(r"[,\s]+", str(item)):
            token = part.strip().lower()
            if token:
                seen.add(token)
    return sorted(seen)


def _flatten_to_text(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (int, float, bool)):
        return [str(value)]
    if isinstance(value, dict):
        parts: list[str] = []
        for k in sorted(value.keys(), key=str):
            parts.append(str(k))
            parts.extend(_flatten_to_text(value[k]))
        return parts
    if isinstance(value, (list, tuple, set)):
        parts = []
        for elem in value:
            parts.extend(_flatten_to_text(elem))
        return parts
    return [str(value)]


def _match_keywords(text: str, keywords: list[str]) -> list[str]:
    haystack = text.lower()
    return [kw for kw in keywords if kw in haystack]


def _compact_graveyard_entry(
    record: dict[str, Any],
    *,
    line_no: int,
    matched_keywords: list[str],
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "line": line_no,
        "matched_keywords": matched_keywords,
    }
    for key in (
        "id",
        "scar_id",
        "signature",
        "hypothesis",
        "hypothesis_tested",
        "falsified_by",
        "symptom_pattern",
        "summary",
        "do_instead",
        "antibody_advice",
        "trust_tier",
        "antibody_state",
        "severity",
        "source",
        "files_touched",
        "owned_globs",
        "tags",
    ):
        val = record.get(key)
        if val not in (None, "", [], {}):
            entry[key] = val
    return entry


def search_graveyard(
    graveyard_path: pathlib.Path,
    keywords: list[str],
    *,
    max_matches: int = DEFAULT_MAX_MATCHES,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Search a JSONL graveyard file for case-insensitive keyword matches (skips inactive scars)."""
    warnings: list[str] = []
    if not keywords or not graveyard_path.exists():
        return [], warnings

    try:
        raw_text = graveyard_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        warnings.append(f"Failed to read graveyard file {graveyard_path}: {exc}")
        return [], warnings

    records_with_line: list[tuple[int, dict[str, Any]]] = []
    by_id: dict[str, dict[str, Any]] = {}
    inactive_ids: set[str] = set()

    for line_no, line in enumerate(raw_text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            warnings.append(
                f"Skipping corrupt JSONL line {line_no} in {graveyard_path}: {exc.msg}"
            )
            continue
        if not isinstance(parsed, dict):
            warnings.append(
                f"Skipping non-object JSONL line {line_no} in {graveyard_path}"
            )
            continue

        event = str(parsed.get("event") or "").strip().lower()
        if event in ("supersede", "quarantine", "expire", "harden"):
            target_id = str(parsed.get("target_id") or "").strip()
            if target_id:
                inactive_ids.add(target_id)
            continue
        if event in ("hit", "prevented"):
            continue

        rec_id = _extract_scar_id(parsed)
        if rec_id:
            by_id[rec_id] = parsed
        records_with_line.append((line_no, parsed))

    matches: list[dict[str, Any]] = []
    now_dt = datetime.now(timezone.utc)
    for line_no, parsed in records_with_line:
        rec_id = _extract_scar_id(parsed)
        if rec_id and rec_id in inactive_ids:
            continue
        status = str(parsed.get("status") or "").strip().lower()
        state = str(parsed.get("antibody_state") or "").strip().lower()
        if (
            status in ("superseded", "quarantined", "expired", "hardened_by_test")
            or state in ("superseded", "expired", "hardened_by_test")
            or parsed.get("quarantined") is True
            or _non_empty(parsed.get("superseded_by"))
            or _non_empty(parsed.get("invalid_at"))
        ):
            continue
        raw_vt = parsed.get("valid_to") or parsed.get("expires_utc")
        if _non_empty(raw_vt):
            vt_dt = _parse_iso_utc(raw_vt)
            if vt_dt is not None and vt_dt <= now_dt:
                continue

        searchable = " ".join(_flatten_to_text(parsed))
        matched = _match_keywords(searchable, keywords)
        if matched:
            matches.append(
                _compact_graveyard_entry(
                    parsed, line_no=line_no, matched_keywords=matched
                )
            )

    matches.sort(key=lambda item: (-len(item["matched_keywords"]), item["line"]))
    if max_matches > 0:
        matches = matches[:max_matches]
    return matches, warnings


def _default_gh_runner(
    args: list[str],
    *,
    timeout: int = DEFAULT_GH_TIMEOUT_S,
    cwd: pathlib.Path | None = None,
) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(cwd) if cwd is not None else None,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _gh_label_names(labels: Any) -> list[str]:
    if not isinstance(labels, list):
        return []
    names: list[str] = []
    for item in labels:
        if isinstance(item, dict) and item.get("name"):
            names.append(str(item["name"]))
        elif isinstance(item, str) and item.strip():
            names.append(item.strip())
    return sorted(names)


def search_github(
    kind: str,
    keywords: list[str],
    *,
    repo_root: pathlib.Path | None = None,
    limit: int = DEFAULT_GH_LIMIT,
    max_matches: int = DEFAULT_MAX_MATCHES,
    gh_runner: GhRunner | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Query GitHub issues or PRs via `gh` CLI (or injected `gh_runner`)."""
    warnings: list[str] = []
    if not keywords:
        return [], warnings

    if kind == "issues":
        args = [
            "issue", "list", "--state", "all",
            "--json", "number,title,state,labels,url",
            "--limit", str(limit),
        ]
    elif kind == "prs":
        args = [
            "pr", "list", "--state", "all",
            "--json", "number,title,state,url",
            "--limit", str(limit),
        ]
    else:
        raise ValueError(f"Unsupported GitHub search kind: {kind!r}")

    runner = gh_runner if gh_runner is not None else _default_gh_runner
    try:
        returncode, stdout, stderr = runner(
            args, timeout=DEFAULT_GH_TIMEOUT_S, cwd=repo_root
        )
    except FileNotFoundError:
        warnings.append(f"gh CLI not found while querying {kind}")
        return [], warnings
    except subprocess.TimeoutExpired:
        warnings.append(f"gh {kind} query timed out after {DEFAULT_GH_TIMEOUT_S}s")
        return [], warnings
    except Exception as exc:  # noqa: BLE001 - degrade gracefully with warning
        warnings.append(f"gh {kind} query failed: {exc}")
        return [], warnings

    if returncode != 0:
        detail = (stderr or stdout or "").strip().splitlines()
        snippet = detail[0][:200] if detail else f"exit code {returncode}"
        warnings.append(f"gh {kind} query returned {returncode}: {snippet}")
        return [], warnings

    try:
        items = json.loads(stdout or "[]")
    except json.JSONDecodeError as exc:
        warnings.append(f"Invalid JSON from gh {kind} query: {exc.msg}")
        return [], warnings

    if not isinstance(items, list):
        warnings.append(f"Unexpected non-list JSON from gh {kind} query")
        return [], warnings

    matches: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        labels = _gh_label_names(item.get("labels")) if kind == "issues" else []
        searchable = " ".join(
            _flatten_to_text([
                item.get("number"),
                item.get("title"),
                item.get("state"),
                item.get("url"),
                labels,
            ])
        )
        matched = _match_keywords(searchable, keywords)
        if not matched:
            continue
        entry: dict[str, Any] = {
            "number": int(item.get("number", 0)),
            "title": str(item.get("title", "")),
            "state": str(item.get("state", "")),
            "url": str(item.get("url", "")),
            "matched_keywords": matched,
        }
        if kind == "issues" and labels:
            entry["labels"] = labels
        matches.append(entry)

    matches.sort(key=lambda entry: (-len(entry["matched_keywords"]), entry["number"]))
    if max_matches > 0:
        matches = matches[:max_matches]
    return matches, warnings


def consult_prior_art(
    keywords: Iterable[str],
    *,
    repo_root: str | pathlib.Path = ".",
    graveyard_path: str | pathlib.Path | None = None,
    include_gh: bool = False,
    limit: int = DEFAULT_GH_LIMIT,
    max_matches: int = DEFAULT_MAX_MATCHES,
    gh_runner: GhRunner | None = None,
) -> dict[str, Any]:
    """Run local graveyard scan and optional GitHub issue/PR search."""
    norm_keywords = normalize_keywords(keywords)
    root_path = pathlib.Path(repo_root)
    gy_path = (
        pathlib.Path(graveyard_path)
        if graveyard_path is not None
        else config_loader.resolve_ops_root(root_path) / "graveyard.jsonl"
    )

    warnings: list[str] = []
    graveyard_matches, gy_warnings = search_graveyard(
        gy_path, norm_keywords, max_matches=max_matches
    )
    warnings.extend(gy_warnings)

    issue_matches: list[dict[str, Any]] = []
    pr_matches: list[dict[str, Any]] = []
    if include_gh or gh_runner is not None:
        issue_matches, issue_warnings = search_github(
            "issues",
            norm_keywords,
            repo_root=root_path,
            limit=limit,
            max_matches=max_matches,
            gh_runner=gh_runner,
        )
        warnings.extend(issue_warnings)
        pr_matches, pr_warnings = search_github(
            "prs",
            norm_keywords,
            repo_root=root_path,
            limit=limit,
            max_matches=max_matches,
            gh_runner=gh_runner,
        )
        warnings.extend(pr_warnings)

    return {
        "keywords": norm_keywords,
        "matches": {
            "graveyard": graveyard_matches,
            "issues": issue_matches,
            "prs": pr_matches,
        },
        "warnings": warnings,
    }


def build_consult_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Consult local .ops/graveyard.jsonl scars and optional GitHub issues/PRs for prior art."
    )
    parser.add_argument(
        "--keywords",
        action="append",
        default=[],
        help="Search keywords (comma-separated and/or whitespace-separated; may be repeated).",
    )
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--graveyard-path", default=None)
    parser.add_argument("--include-gh", action="store_true")
    parser.add_argument("--limit", type=int, default=DEFAULT_GH_LIMIT)
    parser.add_argument("--max-matches", type=int, default=DEFAULT_MAX_MATCHES)
    parser.add_argument("--json", action="store_true", default=True)
    return parser


def consult_main(argv: list[str] | None = None) -> int:
    parser = build_consult_parser()
    args = parser.parse_args(argv)
    report = consult_prior_art(
        args.keywords,
        repo_root=args.repo_root,
        graveyard_path=args.graveyard_path,
        include_gh=args.include_gh,
        limit=args.limit,
        max_matches=args.max_matches,
    )
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return 0


# ---------------------------------------------------------------------------
# Full CLI (`python -m scripts.graveyard_graph`)
# ---------------------------------------------------------------------------

def _emit_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True), flush=True)


def _cmd_record(args: argparse.Namespace) -> int:
    tm = {
        "tools": list(args.tool or []),
        "command_regex": str(args.cmd_regex or ""),
        "file_globs": list(args.glob or []),
        "symbols": list(args.symbol or []),
    }
    rec = record_graveyard_scar(
        args.repo_root,
        source=args.source,
        fingerprint=args.fingerprint or "",
        symptom_pattern=args.symptom,
        antibody_advice=args.advice,
        trigger_matcher=tm,
        owned_globs=args.glob or None,
        tags=args.symbol or None,
        severity=args.severity,
        trust_tier=args.trust_tier,
        falsifying_receipt=args.receipt or "",
        falsifying_receipt_sha256=args.falsifying_receipt_sha256 or "",
        ttl_days=args.ttl_days,
        mast_code=args.mast_code or "",
        graveyard_path=args.graveyard_path,
    )
    _emit_json(rec)
    return 0


def _cmd_promote(args: argparse.Namespace) -> int:
    res = promote_candidates(
        args.repo_root,
        min_recurrence=args.min_recurrence,
        use_jev=bool(args.use_jev),
        graveyard_path=args.graveyard_path,
        index_path=args.index_path,
    )
    _emit_json(res)
    return 0


def _cmd_query(args: argparse.Namespace) -> int:
    tags = list(args.tags or [])
    if args.role:
        tags.append(args.role)
    if args.title:
        tags.extend(t for t in _TOKEN_SPLIT_RE.split(args.title.lower()) if len(t) >= 3)
    if args.include_expired:
        gy_path = resolve_graveyard_path(args.repo_root, graveyard_path=args.graveyard_path)
        scars = _materialize_graveyard_scars(gy_path)
        if args.limit > 0:
            scars = scars[: args.limit]
    else:
        scars = query_active_scars(
            args.repo_root,
            owned_globs=args.glob or None,
            tags=tags or None,
            limit=args.limit,
            graveyard_path=args.graveyard_path,
        )
    if args.json:
        _emit_json(scars)
    else:
        print(
            format_scars_for_launch(
                args.repo_root,
                owned_globs=args.glob or None,
                tags=tags or None,
                graveyard_path=args.graveyard_path,
            )
        )
    return 0


def _cmd_consult(args: argparse.Namespace) -> int:
    report = consult_prior_art(
        args.keywords,
        repo_root=args.repo_root,
        graveyard_path=args.graveyard_path,
        include_gh=bool(args.include_gh),
        limit=args.limit,
        max_matches=args.max_matches,
    )
    _emit_json(report)
    return 0


def _cmd_compile_index(args: argparse.Namespace) -> int:
    res = compile_graveyard_index(
        args.repo_root,
        max_active=args.max_active,
        assert_under_ms=args.assert_under_ms,
        graveyard_path=args.graveyard_path,
        index_path=args.index_path,
    )
    _emit_json(res)
    if res.get("invalid_receipt_ids"):
        return 2
    return 0


def _cmd_harden(args: argparse.Namespace) -> int:
    res = harden_scar(
        args.repo_root,
        args.scar_id,
        args.repro_test,
        graveyard_path=args.graveyard_path,
        index_path=args.index_path,
    )
    _emit_json(res)
    return 0


def _cmd_supersede(args: argparse.Namespace) -> int:
    res = supersede_graveyard_scar(
        args.repo_root,
        old_id=args.old_id,
        superseded_by=args.superseded_by,
        reason=args.reason or "",
        graveyard_path=args.graveyard_path,
    )
    _emit_json(res)
    return 0


def _cmd_quarantine(args: argparse.Namespace) -> int:
    res = quarantine_graveyard_scar(
        args.repo_root,
        args.scar_id,
        reason=args.reason,
        graveyard_path=args.graveyard_path,
    )
    _emit_json(res)
    return 0


def _cmd_compact(args: argparse.Namespace) -> int:
    res = compact_graveyard(
        args.repo_root,
        graveyard_path=args.graveyard_path,
        index_path=args.index_path,
    )
    _emit_json(res)
    return 0


def _cmd_migrate(args: argparse.Namespace) -> int:
    res = migrate_graveyard(
        args.repo_root,
        to_version=args.to_version,
        graveyard_path=args.graveyard_path,
        index_path=args.index_path,
    )
    _emit_json(res)
    return 0


def _add_common_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--repo-root", default=".", help="Repository root directory (default: .)")
    p.add_argument("--json", action="store_true", help="Emit JSON output.")


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Blackboard and bi-temporal graveyard graph v2.0 utilities.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_read = subparsers.add_parser("read", help="Read blackboard entries.")
    _add_common_flags(p_read)
    p_read.add_argument("--scope", default="")
    p_read.add_argument("--kind", default="")
    p_read.add_argument("--type", dest="entry_type", default="")
    p_read.add_argument("--status", default="")
    p_read.add_argument("--key", default="")
    p_read.add_argument("--since-utc", default="")
    p_read.add_argument("--limit", type=int, default=0)
    p_read.add_argument("--for-injection", action="store_true")
    p_read.add_argument("--include-superseded", action="store_true")
    p_read.add_argument("--ops-dir", default=None)
    p_read.add_argument("--blackboard-dir", default=None)
    p_read.add_argument("--summary", action="store_true")
    p_read.set_defaults(func=cmd_board_read)

    p_rec = subparsers.add_parser("record", help="Record a v2.0 graveyard scar.")
    _add_common_flags(p_rec)
    p_rec.add_argument(
        "--source",
        default="manual",
        choices=sorted(VALID_GRAVEYARD_SOURCES),
        help="Origin of the graveyard scar (default: manual).",
    )
    p_rec.add_argument(
        "--fingerprint",
        default="",
        help="Optional deterministic sha256 fingerprint override for deduplication.",
    )
    p_rec.add_argument(
        "--symptom",
        required=True,
        help="Required failure symptom pattern or short summary describing what broke.",
    )
    p_rec.add_argument(
        "--advice",
        default="",
        help="Concise antibody advice (what to do instead; truncated to 200 chars).",
    )
    p_rec.add_argument(
        "--glob",
        action="append",
        default=[],
        help="Relative file glob pattern this scar applies to (may be repeated).",
    )
    p_rec.add_argument(
        "--tool",
        action="append",
        default=[],
        help="Tool name for trigger matching (may be repeated).",
    )
    p_rec.add_argument(
        "--cmd-regex",
        default="",
        help="Optional regex matched against commands for trigger matching.",
    )
    p_rec.add_argument(
        "--symbol",
        action="append",
        default=[],
        help="Symbol or tag associated with this scar (may be repeated).",
    )
    p_rec.add_argument(
        "--severity",
        default="P1",
        choices=("P0", "P1", "P2"),
        help="Scar severity level (default: P1).",
    )
    p_rec.add_argument(
        "--trust-tier",
        default="receipt_verified",
        choices=sorted(VALID_GRAVEYARD_TRUST_TIERS),
        help="Provenance trust tier (default: receipt_verified).",
    )
    p_rec.add_argument(
        "--receipt",
        default="",
        help="Falsifying receipt / command evidence recorded as falsifying_receipt.",
    )
    p_rec.add_argument(
        "--falsifying-receipt-sha256",
        default="",
        help="64-hex SHA-256 digest of the falsifying receipt (optional 'sha256:' prefix).",
    )
    p_rec.add_argument(
        "--ttl-days",
        type=float,
        default=None,
        help="Optional time-to-live in days before the scar expires.",
    )
    p_rec.add_argument(
        "--mast-code",
        default="",
        help="Optional MAST taxonomy code linked to this failure.",
    )
    p_rec.add_argument(
        "--graveyard-path",
        default=None,
        help="Override path to the graveyard JSONL file.",
    )
    p_rec.set_defaults(func=_cmd_record)

    p_prom = subparsers.add_parser("promote", help="Promote friction candidates and deopt bailouts.")
    _add_common_flags(p_prom)
    p_prom.add_argument("--min-recurrence", type=int, default=2)
    p_prom.add_argument("--use-jev", action="store_true")
    p_prom.add_argument("--graveyard-path", default=None)
    p_prom.add_argument("--index-path", default=None)
    p_prom.set_defaults(func=_cmd_promote)

    p_qry = subparsers.add_parser("query", help="Query active graveyard scars.")
    _add_common_flags(p_qry)
    p_qry.add_argument("--glob", action="append", default=[])
    p_qry.add_argument("--tags", action="append", default=[])
    p_qry.add_argument("--role", default="")
    p_qry.add_argument("--title", default="")
    p_qry.add_argument("--limit", type=int, default=DEFAULT_MAX_INJECTED_SCARS)
    p_qry.add_argument("--include-expired", action="store_true")
    p_qry.add_argument("--graveyard-path", default=None)
    p_qry.set_defaults(func=_cmd_query)

    p_con = subparsers.add_parser("consult", help="Consult prior art in graveyard and optional GitHub.")
    _add_common_flags(p_con)
    p_con.add_argument(
        "--keywords",
        action="append",
        default=[],
        help="Search keywords (comma-separated and/or whitespace-separated; may be repeated).",
    )
    p_con.add_argument("--include-gh", action="store_true")
    p_con.add_argument("--limit", type=int, default=DEFAULT_GH_LIMIT)
    p_con.add_argument("--max-matches", type=int, default=DEFAULT_MAX_MATCHES)
    p_con.add_argument("--graveyard-path", default=None)
    p_con.set_defaults(func=_cmd_consult)

    p_idx = subparsers.add_parser("compile-index", help="Compile atomic .ops/graveyard_scars_index.json.")
    _add_common_flags(p_idx)
    p_idx.add_argument("--assert-under-ms", type=float, default=None)
    p_idx.add_argument("--max-active", type=int, default=DEFAULT_MAX_ACTIVE_SCARS)
    p_idx.add_argument("--graveyard-path", default=None)
    p_idx.add_argument("--index-path", default=None)
    p_idx.set_defaults(func=_cmd_compile_index)

    p_hard = subparsers.add_parser("harden", help="Harden a scar with a repro test and remove from index.")
    _add_common_flags(p_hard)
    p_hard.add_argument("--scar-id", required=True)
    p_hard.add_argument("--repro-test", required=True)
    p_hard.add_argument("--graveyard-path", default=None)
    p_hard.add_argument("--index-path", default=None)
    p_hard.set_defaults(func=_cmd_harden)

    p_sup = subparsers.add_parser("supersede", help="Supersede an existing graveyard scar.")
    _add_common_flags(p_sup)
    p_sup.add_argument("--old-id", required=True)
    p_sup.add_argument("--superseded-by", required=True)
    p_sup.add_argument("--reason", default="")
    p_sup.add_argument("--graveyard-path", default=None)
    p_sup.set_defaults(func=_cmd_supersede)

    p_quar = subparsers.add_parser("quarantine", help="Quarantine an existing graveyard scar.")
    _add_common_flags(p_quar)
    p_quar.add_argument("--scar-id", required=True)
    p_quar.add_argument("--reason", required=True)
    p_quar.add_argument("--graveyard-path", default=None)
    p_quar.set_defaults(func=_cmd_quarantine)

    p_cmp = subparsers.add_parser("compact", help="Compact graveyard JSONL and archive history.")
    _add_common_flags(p_cmp)
    p_cmp.add_argument("--graveyard-path", default=None)
    p_cmp.add_argument("--index-path", default=None)
    p_cmp.set_defaults(func=_cmd_compact)

    p_mig = subparsers.add_parser("migrate", help="Migrate graveyard JSONL schema version.")
    _add_common_flags(p_mig)
    p_mig.add_argument("--to-version", default="2.0")
    p_mig.add_argument("--graveyard-path", default=None)
    p_mig.add_argument("--index-path", default=None)
    p_mig.set_defaults(func=_cmd_migrate)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    except TimeoutError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 1


__all__ = [
    "BLACKBOARD_TYPED_SCHEMAS",
    "DEFAULT_FRICTION_CANDIDATES_RELPATH",
    "DEFAULT_GH_LIMIT",
    "DEFAULT_GH_TIMEOUT_S",
    "DEFAULT_GRAVEYARD_RELPATH",
    "DEFAULT_MAX_ACTIVE_SCARS",
    "DEFAULT_MAX_CHARS",
    "DEFAULT_MAX_INJECTED_CHARS",
    "DEFAULT_MAX_INJECTED_SCARS",
    "DEFAULT_MAX_ITEMS",
    "DEFAULT_MAX_MATCHES",
    "DEFAULT_RSI_EVENTS_RELPATH",
    "GRAVEYARD_INDEX_RELPATH",
    "GRAVEYARD_INDEX_SCHEMA_VERSION",
    "GRAVEYARD_JSONL_RELPATH",
    "GRAVEYARD_SCHEMA_VERSION",
    "GhRunner",
    "LEGACY_BLACKBOARD_KINDS",
    "MAX_ANTIBODY_ADVICE_CHARS",
    "MIGRATORS",
    "SEVERITY_WEIGHTS",
    "TYPED_BLACKBOARD_KINDS",
    "VALID_ANTIBODY_STATES",
    "VALID_BLACKBOARD_KINDS",
    "VALID_BLACKBOARD_STATUSES",
    "VALID_GRAVEYARD_EVENTS",
    "VALID_GRAVEYARD_SOURCES",
    "VALID_GRAVEYARD_TRUST_TIERS",
    "VALID_SEVERITIES",
    "blackboard_clear",
    "blackboard_post",
    "blackboard_read",
    "blackboard_supersede",
    "build_consult_parser",
    "build_parser",
    "build_recall_parser",
    "check_self_corpus_tolerance",
    "classify_graveyard_entry",
    "cmd_board_clear",
    "cmd_board_post",
    "cmd_board_read",
    "compact_graveyard",
    "compile_graveyard_index",
    "compute_ast_hash",
    "compute_scar_fingerprint",
    "consult_main",
    "consult_prior_art",
    "derive_scar_id",
    "discover_graveyard_paths",
    "expire_graveyard_scar",
    "format_scars_for_launch",
    "harden_scar",
    "load_astra_scars",
    "load_graveyard_entries",
    "main",
    "migrate_graveyard",
    "normalize_keywords",
    "promote_candidates",
    "quarantine_graveyard_scar",
    "query_active_scars",
    "query_graveyard_recall",
    "recall_main",
    "record_graveyard_scar",
    "record_scar_hit",
    "record_scar_prevented",
    "render_graveyard_recall",
    "resolve_blackboard_dir",
    "resolve_graveyard_index_path",
    "resolve_graveyard_path",
    "search_github",
    "search_graveyard",
    "seed_graveyard_entry",
    "supersede_graveyard_scar",
    "update_guard_e_value",
]


if __name__ == "__main__":
    raise SystemExit(main())
