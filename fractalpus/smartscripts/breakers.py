"""G1–G6 fail-closed circuit breakers for Fractalpus SmartScripts.

Pure stdlib + in-package reuses only (zero third-party dependencies, zero
invented hard caps — thresholds are optional caller/config parameters or reuse
``TRACE_MAX_ABORTS`` from ``fractalpus.smartscripts._primitives``).
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fractalpus._paths import load_plugin_script
from fractalpus.smartscripts._primitives import TRACE_MAX_ABORTS, TraceAbortTracker
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.train_state import is_pid_alive

if TYPE_CHECKING:
    from fractalpus.smartscripts.breaker_half_open_probe import (
        HalfOpenProbeReceipt,
        probe_breaker_half_open_recovery,
    )

try:  # Opportunistic reuse when plugin script is available.
    _repo_extract_cli_subcommands_ast = load_plugin_script(
        "sync_living_docs"
    )._extract_cli_subcommands_ast
except Exception:  # noqa: BLE001 - wheel / missing-script fallback
    _repo_extract_cli_subcommands_ast = None

if os.name == "nt":
    import msvcrt
else:  # pragma: no cover - POSIX path
    import fcntl

__all__ = [
    "BREAKER_STATES",
    "BreakerResult",
    "CircuitBreakerPolicy",
    "CircuitBreakerRegistry",
    "CircuitBreakerTransition",
    "HalfOpenProbeReceipt",
    "LockContentionError",
    "SmartScriptCircuitBreaker",
    "check_g1_preflight",
    "check_g2_retry_cause",
    "check_g3_freshness_contract",
    "check_g4_author_loop",
    "check_g5_worktree_hygiene",
    "check_g6_payload_merge_gate",
    "decode_log_bytes",
    "extract_cli_subcommands",
    "file_lock",
    "fingerprint_cause",
    "fingerprint_diff",
    "main",
    "probe_breaker_half_open_recovery",
    "probe_indexless_merge_tree",
]

BREAKER_STATES = ("closed", "open", "half_open", "demoted")
_VALID_BREAKERS = frozenset({"G1", "G2", "G3", "G4", "G5", "G6"})
_VALID_STATUSES = frozenset({"PASS", "TRIP", "VERIFIED_NOOP"})


class LockContentionError(TimeoutError):
    """Raised when a cross-platform OS file lock cannot be acquired."""

    def __init__(self, message: str, *, lock_path: str | Path | None = None) -> None:
        super().__init__(message)
        self.lock_path = str(lock_path) if lock_path is not None else None


@dataclass(frozen=True)
class BreakerResult:
    """Structured verdict emitted by every G1–G6 circuit breaker."""

    breaker: str
    status: str
    code: str
    reason: str
    expiry: str | None
    exit_code: int
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.breaker not in _VALID_BREAKERS:
            raise ValueError(f"Invalid breaker id: {self.breaker!r}")
        if self.status not in _VALID_STATUSES:
            raise ValueError(f"Invalid breaker status: {self.status!r}")
        if self.status == "TRIP":
            if not isinstance(self.reason, str) or not self.reason.strip():
                raise ValueError("TRIP BreakerResult requires a non-empty reason")
            if not isinstance(self.expiry, str) or not self.expiry.strip():
                raise ValueError("TRIP BreakerResult requires a non-empty ISO-8601 UTC expiry")
            if self.exit_code == 0:
                raise ValueError("TRIP BreakerResult requires a non-zero exit_code")

    def to_dict(self) -> dict[str, Any]:
        return {
            "breaker": self.breaker,
            "status": self.status,
            "code": self.code,
            "reason": self.reason,
            "expiry": self.expiry,
            "exit_code": self.exit_code,
            "details": dict(self.details),
        }


def _utc_iso(ts: float | None = None) -> str:
    dt = datetime.now(timezone.utc) if ts is None else datetime.fromtimestamp(float(ts), tz=timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def _parse_iso_ts(value: str) -> float:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _finite_ts(ts: float | None) -> float:
    if ts is None:
        return time.time()
    val = float(ts)
    return val if math.isfinite(val) else time.time()


def _trip(
    breaker: str,
    code: str,
    reason: str,
    *,
    details: dict[str, Any] | None = None,
    exit_code: int = 2,
    expiry_s: float = 3600.0,
    now_s: float | None = None,
) -> BreakerResult:
    base_ts = _finite_ts(now_s)
    raw_expiry = float(expiry_s)
    ttl_s = max(0.0, raw_expiry) if math.isfinite(raw_expiry) else 3600.0
    clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else f"{breaker} tripped ({code})"
    return BreakerResult(
        breaker=breaker,
        status="TRIP",
        code=code,
        reason=clean_reason,
        expiry=_utc_iso(base_ts + ttl_s),
        exit_code=int(exit_code) if int(exit_code) != 0 else 2,
        details=dict(details or {}),
    )


def _pass(
    breaker: str,
    code: str,
    reason: str = "",
    *,
    details: dict[str, Any] | None = None,
) -> BreakerResult:
    return BreakerResult(
        breaker=breaker,
        status="PASS",
        code=code,
        reason=reason,
        expiry=None,
        exit_code=0,
        details=dict(details or {}),
    )


def fingerprint_cause(text: str) -> str:
    """Normalize and SHA-256 fingerprint a failure cause string."""
    normalized = " ".join(str(text).strip().lower().split())
    return hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()


def fingerprint_diff(text: str | bytes) -> str:
    """SHA-256 fingerprint for patch/diff content."""
    data = text if isinstance(text, (bytes, bytearray)) else str(text).encode("utf-8", errors="replace")
    return hashlib.sha256(bytes(data)).hexdigest()


def _extract_cli_subcommands_ast_fallback(cli_path: Path) -> list[str]:
    """Pure-stdlib AST fallback matching scripts/sync_living_docs.py."""
    if not cli_path.is_file():
        return []
    try:
        source = cli_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(cli_path))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return []

    build_fn: ast.FunctionDef | None = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "build_parser":
            build_fn = node
            break
    if build_fn is None:
        return []

    nodes: list[ast.AST] = []
    stack: list[ast.AST] = list(build_fn.body)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        nodes.append(cur)
        stack.extend(ast.iter_child_nodes(cur))

    parser_vars: set[str] = set()
    nested_parser_vars: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Assign):
            val = node.value
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            val = node.value
            targets = [node.target]
        else:
            continue
        if not isinstance(val, ast.Call):
            continue
        func = val.func
        is_arg_parser = (
            (isinstance(func, ast.Name) and func.id == "ArgumentParser")
            or (isinstance(func, ast.Attribute) and func.attr == "ArgumentParser")
        )
        is_add_parser = isinstance(func, ast.Attribute) and func.attr == "add_parser"
        for target in targets:
            if isinstance(target, ast.Name):
                if is_arg_parser:
                    parser_vars.add(target.id)
                elif is_add_parser:
                    nested_parser_vars.add(target.id)

    subparsers_vars: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Assign):
            val = node.value
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            val = node.value
            targets = [node.target]
        else:
            continue
        if (
            isinstance(val, ast.Call)
            and isinstance(val.func, ast.Attribute)
            and val.func.attr == "add_subparsers"
            and isinstance(val.func.value, ast.Name)
        ):
            caller_name = val.func.value.id
            if parser_vars:
                if caller_name not in parser_vars:
                    continue
            elif caller_name in nested_parser_vars:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    subparsers_vars.add(target.id)

    commands: set[str] = set()
    for node in nodes:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_parser"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in subparsers_vars
            and node.args
        ):
            first_arg = node.args[0]
            if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                cmd = first_arg.value
                if cmd and not cmd.startswith("_"):
                    commands.add(cmd)
    return sorted(commands)


def extract_cli_subcommands(cli_path: Path | str) -> list[str]:
    """Extract top-level subcommands from ``build_parser()`` in ``cli_path``."""
    path = Path(cli_path)
    if _repo_extract_cli_subcommands_ast is not None:
        return list(_repo_extract_cli_subcommands_ast(path))
    return _extract_cli_subcommands_ast_fallback(path)


def decode_log_bytes(raw: bytes) -> str:
    """Decode raw log bytes supporting UTF-16LE/BE BOM, NUL-heuristic UTF-16LE, UTF-8, and replacement fallback."""
    if not raw:
        return ""
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", errors="replace")
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    if len(raw) >= 2:
        odd_nuls = sum(1 for i in range(1, len(raw), 2) if raw[i] == 0)
        pairs = max(1, len(raw) // 2)
        if odd_nuls / pairs >= 0.3:
            padded = raw if len(raw) % 2 == 0 else raw + b"\x00"
            return padded.decode("utf-16-le", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def _try_acquire_os_lock(fd: int) -> bool:
    if os.name == "nt":
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    else:  # pragma: no cover - POSIX path
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        except OSError:
            return False


def _release_os_lock(fd: int) -> None:
    if os.name == "nt":
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:  # pragma: no cover - POSIX path
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


@contextmanager
def file_lock(
    lock_path: Path | str,
    *,
    timeout_s: float = 0.0,
    write_pid: bool = True,
) -> Iterator[Path]:
    """Cross-platform non-blocking kernel OS file lock context manager."""
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    acquired = False
    raw_timeout = float(timeout_s)
    safe_timeout = max(0.0, raw_timeout) if math.isfinite(raw_timeout) else 0.0
    deadline = time.monotonic() + safe_timeout
    try:
        # Ensure at least 1 byte exists for Windows msvcrt byte-range locking.
        if os.fstat(fd).st_size == 0:
            os.write(fd, b" ")
            os.lseek(fd, 0, os.SEEK_SET)
        while True:
            if _try_acquire_os_lock(fd):
                acquired = True
                break
            if time.monotonic() >= deadline:
                raise LockContentionError(
                    f"Lock is currently held by another process: {path}",
                    lock_path=path,
                )
            time.sleep(0.02)

        if write_pid:
            payload = f"{os.getpid()}\n".encode("ascii")
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                os.ftruncate(fd, 0)
                os.write(fd, payload)
                os.fsync(fd)
            except OSError:
                pass
        yield path
    finally:
        if acquired:
            _release_os_lock(fd)
        try:
            os.close(fd)
        except OSError:
            pass


def probe_indexless_merge_tree(
    repo_root: Path | str,
    base_ref: str,
    head_ref: str,
    *,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Run ``git merge-tree --write-tree`` without mutating worktree index or files."""
    root = Path(repo_root)
    cmd = ["git", "-C", str(root), "merge-tree", "--write-tree", str(base_ref), str(head_ref)]
    raw_timeout = float(timeout_s)
    safe_timeout = raw_timeout if math.isfinite(raw_timeout) and raw_timeout > 0.0 else 30.0
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=False,
            check=False,
            timeout=safe_timeout,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "has_conflict": False,
            "tree_oid": None,
            "returncode": 124,
            "output": f"git merge-tree timed out after {safe_timeout:.2f}s: {exc}",
            "mode": "timeout",
        }
    except OSError as exc:
        return {
            "ok": False,
            "has_conflict": False,
            "tree_oid": None,
            "returncode": -1,
            "output": str(exc),
            "mode": "unavailable",
        }

    stdout = decode_log_bytes(proc.stdout or b"")
    stderr = decode_log_bytes(proc.stderr or b"")
    combined = (stdout + ("\n" + stderr if stderr else "")).strip()

    if proc.returncode == 0:
        first_line = stdout.strip().splitlines()[0].strip() if stdout.strip() else None
        return {
            "ok": True,
            "has_conflict": False,
            "tree_oid": first_line,
            "returncode": 0,
            "output": combined,
            "mode": "write-tree",
        }

    low = combined.lower()
    if "unknown option" in low and "write-tree" in low:
        return {
            "ok": False,
            "has_conflict": False,
            "tree_oid": None,
            "returncode": proc.returncode,
            "output": combined,
            "mode": "unsupported_write_tree",
        }

    has_conflict = proc.returncode == 1 or "conflict" in low
    return {
        "ok": False,
        "has_conflict": has_conflict,
        "tree_oid": stdout.strip().splitlines()[0].strip() if stdout.strip() else None,
        "returncode": proc.returncode,
        "output": combined,
        "mode": "write-tree",
    }


def check_g1_preflight(
    *,
    worktree_path: Path | str | None = None,
    required_paths: Sequence[Path | str] = (),
    required_commands: Sequence[str] = ("git",),
    require_python: bool = True,
    min_free_bytes: int | None = None,
    expiry_s: float = 3600.0,
) -> BreakerResult:
    """G1: Preflight worktree, required paths, binaries, Python, and optional disk floor."""
    root = Path(worktree_path) if worktree_path is not None else Path.cwd()
    if not root.exists():
        return _trip(
            "G1",
            "G1_MISSING_WORKTREE",
            f"Worktree path does not exist: {root}",
            details={"worktree_path": str(root)},
            expiry_s=expiry_s,
        )

    missing_paths = [str(Path(p)) for p in required_paths if not Path(p).exists()]
    if missing_paths:
        return _trip(
            "G1",
            "G1_MISSING_WORKTREE",
            f"Required path(s) missing: {', '.join(missing_paths)}",
            details={"worktree_path": str(root), "missing_paths": missing_paths},
            expiry_s=expiry_s,
        )

    missing_bins: list[str] = []
    for cmd in required_commands:
        if not cmd or shutil.which(str(cmd)) is None:
            missing_bins.append(str(cmd))
    if require_python and (not sys.executable or not Path(sys.executable).exists()):
        missing_bins.append(sys.executable or "python")
    if missing_bins:
        return _trip(
            "G1",
            "G1_MISSING_BINARY",
            f"Required binary missing: {', '.join(missing_bins)}",
            details={"missing_binaries": missing_bins},
            expiry_s=expiry_s,
        )

    free_bytes: int | None = None
    if min_free_bytes is not None:
        if isinstance(min_free_bytes, bool) or not isinstance(min_free_bytes, int) or min_free_bytes < 0:
            return _trip(
                "G1",
                "G1_INVALID_CONFIG",
                f"Invalid min_free_bytes threshold: {min_free_bytes!r}",
                details={"worktree_path": str(root), "min_free_bytes": repr(min_free_bytes)},
                expiry_s=expiry_s,
            )
        usage = shutil.disk_usage(root)
        free_bytes = int(usage.free)
        if free_bytes < min_free_bytes:
            return _trip(
                "G1",
                "G1_LOW_DISK",
                f"Free disk space {free_bytes} bytes is below required {min_free_bytes} bytes",
                details={
                    "worktree_path": str(root),
                    "free_bytes": free_bytes,
                    "min_free_bytes": min_free_bytes,
                },
                expiry_s=expiry_s,
            )

    return _pass(
        "G1",
        "G1_PREFLIGHT_OK",
        details={
            "worktree_path": str(root),
            "required_commands": list(required_commands),
            "python_executable": sys.executable if require_python else None,
            "free_bytes": free_bytes,
        },
    )


def check_g2_retry_cause(
    *,
    tracker: TraceAbortTracker | None = None,
    cause_signature: str | None = None,
    cause_counts: Mapping[str, int] | None = None,
    max_aborts: int = TRACE_MAX_ABORTS,
    max_same_cause: int | None = None,
    now_s: float | None = None,
    expiry_s: float = 3600.0,
) -> BreakerResult:
    """G2: Retry-cause loop breaker reusing ``TraceAbortTracker``."""
    raw_threshold = max_same_cause if max_same_cause is not None else max_aborts
    if isinstance(raw_threshold, bool) or not isinstance(raw_threshold, int) or raw_threshold < 1:
        return _trip(
            "G2",
            "G2_INVALID_CONFIG",
            f"Invalid retry threshold: {raw_threshold!r}",
            details={"threshold": repr(raw_threshold)},
            expiry_s=expiry_s,
            now_s=now_s,
        )
    threshold = raw_threshold
    active_tracker = tracker
    if active_tracker is not None and active_tracker.is_blacklisted(now_s=now_s):
        remaining = float(active_tracker.cooldown_remaining_s(now_s=now_s))
        safe_remaining = max(0.0, remaining) if math.isfinite(remaining) else 0.0
        raw_expiry = float(expiry_s)
        safe_expiry = max(0.0, raw_expiry) if math.isfinite(raw_expiry) else 3600.0
        return _trip(
            "G2",
            "G2_TRACE_BLACKLISTED",
            f"TraceAbortTracker is blacklisted (abort_count={active_tracker.abort_count}, cooldown_remaining_s={safe_remaining:.2f})",
            details={
                "tracker_state": active_tracker.state,
                "abort_count": active_tracker.abort_count,
                "cooldown_remaining_s": safe_remaining,
            },
            expiry_s=max(safe_expiry, safe_remaining),
            now_s=now_s,
        )

    counts = dict(cause_counts or {})
    fp = fingerprint_cause(cause_signature) if cause_signature is not None else None
    repeated_count = 0
    if fp is not None:
        raw_count = counts.get(fp, counts.get(cause_signature, 0))  # type: ignore[arg-type]
        repeated_count = int(raw_count)
    elif counts:
        repeated_count = max(int(v) for v in counts.values())

    if repeated_count >= threshold:
        return _trip(
            "G2",
            "G2_CAUSE_LOOP_TRIP",
            f"Identical failure cause repeated {repeated_count} times (threshold={threshold})",
            details={
                "cause_fingerprint": fp,
                "repeated_count": repeated_count,
                "threshold": threshold,
            },
            expiry_s=expiry_s,
            now_s=now_s,
        )

    return _pass(
        "G2",
        "G2_RETRY_OK",
        details={
            "cause_fingerprint": fp,
            "repeated_count": repeated_count,
            "threshold": threshold,
            "tracker_state": active_tracker.state if active_tracker is not None else None,
        },
    )


def check_g3_freshness_contract(
    *,
    payload: Mapping[str, Any] | None = None,
    required_keys: Sequence[str] = (),
    timestamp_iso: str | None = None,
    max_age_s: float | None = None,
    cli_path: Path | str | None = None,
    expected_subcommands: Sequence[str] | None = None,
    now_s: float | None = None,
    expiry_s: float = 3600.0,
) -> BreakerResult:
    """G3: Contract key presence, freshness age check, and CLI AST drift gate."""
    if required_keys:
        data = dict(payload or {})
        missing = [k for k in required_keys if k not in data]
        if missing:
            return _trip(
                "G3",
                "G3_MISSING_KEYS",
                f"Contract payload missing required key(s): {', '.join(missing)}",
                details={"missing_keys": missing},
                expiry_s=expiry_s,
                now_s=now_s,
            )

    age_s: float | None = None
    if timestamp_iso is not None and max_age_s is not None:
        current_ts = time.time() if now_s is None else float(now_s)
        try:
            payload_ts = _parse_iso_ts(timestamp_iso)
        except ValueError as exc:
            return _trip(
                "G3",
                "G3_CONTRACT_STALE",
                f"Invalid ISO-8601 contract timestamp {timestamp_iso!r}: {exc}",
                details={"timestamp_iso": timestamp_iso},
                expiry_s=expiry_s,
                now_s=current_ts,
            )
        age_s = current_ts - payload_ts
        max_age_val = float(max_age_s)
        if not math.isfinite(max_age_val) or max_age_val < 0.0:
            return _trip(
                "G3",
                "G3_CONTRACT_STALE",
                f"Invalid max_age_s threshold: {max_age_s!r}",
                details={"timestamp_iso": timestamp_iso, "age_s": age_s, "max_age_s": max_age_s},
                expiry_s=expiry_s,
                now_s=current_ts,
            )
        if not math.isfinite(age_s) or age_s > max_age_val:
            return _trip(
                "G3",
                "G3_CONTRACT_STALE",
                f"Contract payload age {age_s:.2f}s exceeds max_age_s={max_age_val:.2f}s",
                details={"timestamp_iso": timestamp_iso, "age_s": age_s, "max_age_s": max_age_val},
                expiry_s=expiry_s,
                now_s=current_ts,
            )

    extracted: list[str] | None = None
    if cli_path is not None:
        extracted = extract_cli_subcommands(cli_path)
        if expected_subcommands is not None:
            expected_set = set(expected_subcommands)
            actual_set = set(extracted)
            missing_cmds = sorted(expected_set - actual_set)
            extra_cmds = sorted(actual_set - expected_set)
            if missing_cmds or extra_cmds:
                return _trip(
                    "G3",
                    "G3_CLI_DRIFT",
                    f"CLI subcommand drift detected (missing={missing_cmds}, extra={extra_cmds})",
                    details={
                        "cli_path": str(cli_path),
                        "missing_subcommands": missing_cmds,
                        "extra_subcommands": extra_cmds,
                        "actual_subcommands": extracted,
                    },
                    expiry_s=expiry_s,
                    now_s=now_s,
                )

    return _pass(
        "G3",
        "G3_CONTRACT_OK",
        details={
            "age_s": age_s,
            "cli_subcommand_count": len(extracted) if extracted is not None else None,
        },
    )


def check_g4_author_loop(
    *,
    diff_hashes: Sequence[str] = (),
    already_satisfied: bool = False,
    max_repeats: int = 2,
    expiry_s: float = 3600.0,
) -> BreakerResult:
    """G4: Author loop breaker with explicit ``VERIFIED_NOOP`` support."""
    if already_satisfied:
        return BreakerResult(
            breaker="G4",
            status="VERIFIED_NOOP",
            code="G4_VERIFIED_NOOP",
            reason="Desired state is already satisfied; no author edit required.",
            expiry=None,
            exit_code=0,
            details={"already_satisfied": True},
        )

    limit_raw = max_repeats
    if isinstance(limit_raw, bool) or not isinstance(limit_raw, int) or limit_raw < 1:
        return _trip(
            "G4",
            "G4_INVALID_CONFIG",
            f"Invalid max_repeats threshold: {limit_raw!r}",
            details={"max_repeats": repr(limit_raw)},
            expiry_s=expiry_s,
        )
    limit = max(2, limit_raw)
    hashes = [str(h) for h in diff_hashes if str(h)]
    if len(hashes) >= limit:
        trailing = hashes[-limit:]
        if len(set(trailing)) == 1:
            return _trip(
                "G4",
                "G4_AUTHOR_LOOP_TRIP",
                f"Identical patch hash repeated {limit} consecutive attempts: {trailing[0][:12]}",
                details={"repeated_hash": trailing[0], "repeats": limit},
                expiry_s=expiry_s,
            )

    return _pass(
        "G4",
        "G4_AUTHOR_OK",
        details={"attempt_count": len(hashes), "max_repeats": limit},
    )


def check_g5_worktree_hygiene(
    *,
    lock_path: Path | str | None = None,
    lock_pid: int | None = None,
    holder_pid: int | None = None,
    forbidden_paths: Sequence[Path | str] = (),
    repo_root: Path | str | None = None,
    base_ref: str | None = None,
    head_ref: str | None = None,
    expiry_s: float = 3600.0,
) -> BreakerResult:
    """G5: Worktree hygiene (PID liveness, OS lock contention, forbidden files, merge-tree)."""
    pid_to_check = holder_pid if holder_pid is not None else lock_pid
    if pid_to_check is not None:
        if is_pid_alive(pid_to_check):
            return _trip(
                "G5",
                "G5_LOCK_CONTENTION",
                f"Lock is held by active PID {pid_to_check}",
                details={"pid": pid_to_check, "pid_alive": True},
                expiry_s=expiry_s,
            )
        return _trip(
            "G5",
            "G5_STALE_PID_LOCK",
            f"Stale lock references dead PID {pid_to_check}",
            details={"pid": pid_to_check, "pid_alive": False},
            expiry_s=expiry_s,
        )

    if lock_path is not None:
        try:
            with file_lock(lock_path, timeout_s=0.0, write_pid=False):
                pass
        except LockContentionError as exc:
            return _trip(
                "G5",
                "G5_LOCK_CONTENTION",
                str(exc),
                details={"lock_path": str(lock_path)},
                expiry_s=expiry_s,
            )

    existing_forbidden = [str(Path(p)) for p in forbidden_paths if Path(p).exists()]
    if existing_forbidden:
        return _trip(
            "G5",
            "G5_FORBIDDEN_FILE",
            f"Forbidden file(s) present: {', '.join(existing_forbidden)}",
            details={"forbidden_paths": existing_forbidden},
            expiry_s=expiry_s,
        )

    merge_probe: dict[str, Any] | None = None
    if repo_root is not None and base_ref is not None and head_ref is not None:
        merge_probe = probe_indexless_merge_tree(repo_root, base_ref, head_ref)
        if merge_probe.get("has_conflict"):
            return _trip(
                "G5",
                "G5_MERGE_TREE_CONFLICT",
                f"Indexless merge-tree conflict between {base_ref} and {head_ref}",
                details={"merge_probe": merge_probe},
                expiry_s=expiry_s,
            )

    return _pass(
        "G5",
        "G5_HYGIENE_OK",
        details={
            "lock_path": str(lock_path) if lock_path is not None else None,
            "merge_probe": merge_probe,
        },
    )


def check_g6_payload_merge_gate(
    *,
    raw_payload: str | bytes | Mapping[str, Any] | None = None,
    required_keys: Sequence[str] = (),
    max_bytes: int | None = None,
    outage_tracker: TraceAbortTracker | None = None,
    now_s: float | None = None,
    branch_name: str | None = None,
    disallowed_branches: Sequence[str] = ("main", "master"),
    conflict_probe: Mapping[str, Any] | None = None,
    gate_exit_codes: Mapping[str, int] | None = None,
    expiry_s: float = 3600.0,
) -> BreakerResult:
    """G6: Payload validation, outage cooldown, and merge gate breaker."""
    if outage_tracker is not None and outage_tracker.is_blacklisted(now_s=now_s):
        raw_remaining = float(outage_tracker.cooldown_remaining_s(now_s=now_s))
        safe_remaining = max(0.0, raw_remaining) if math.isfinite(raw_remaining) else 0.0
        raw_expiry = float(expiry_s)
        safe_expiry = max(0.0, raw_expiry) if math.isfinite(raw_expiry) else 3600.0
        return _trip(
            "G6",
            "G6_OUTAGE_OPEN",
            f"Outage circuit open (cooldown_remaining_s={safe_remaining:.2f})",
            details={"tracker_state": outage_tracker.state, "cooldown_remaining_s": safe_remaining},
            expiry_s=max(safe_expiry, safe_remaining),
            now_s=now_s,
        )

    parsed_payload: Mapping[str, Any] | None = None
    payload_bytes: int | None = None
    if raw_payload is not None:
        if isinstance(raw_payload, Mapping):
            parsed_payload = raw_payload
            payload_bytes = len(json.dumps(dict(raw_payload), sort_keys=True).encode("utf-8"))
        else:
            raw_bytes = (
                bytes(raw_payload)
                if isinstance(raw_payload, (bytes, bytearray))
                else str(raw_payload).encode("utf-8")
            )
            payload_bytes = len(raw_bytes)
            if max_bytes is not None and payload_bytes > int(max_bytes):
                return _trip(
                    "G6",
                    "G6_PAYLOAD_TOO_LARGE",
                    f"Payload size {payload_bytes} bytes exceeds max_bytes={int(max_bytes)}",
                    details={"payload_bytes": payload_bytes, "max_bytes": int(max_bytes)},
                    expiry_s=expiry_s,
                    now_s=now_s,
                )
            try:
                decoded = json.loads(decode_log_bytes(raw_bytes))
            except json.JSONDecodeError as exc:
                return _trip(
                    "G6",
                    "G6_PAYLOAD_INVALID",
                    f"Payload is not valid JSON: {exc}",
                    details={"payload_bytes": payload_bytes},
                    expiry_s=expiry_s,
                    now_s=now_s,
                )
            if not isinstance(decoded, Mapping):
                return _trip(
                    "G6",
                    "G6_PAYLOAD_INVALID",
                    f"Payload JSON root must be an object, got {type(decoded).__name__}",
                    details={"payload_bytes": payload_bytes},
                    expiry_s=expiry_s,
                    now_s=now_s,
                )
            parsed_payload = decoded

        if max_bytes is not None and payload_bytes is not None and payload_bytes > int(max_bytes):
            return _trip(
                "G6",
                "G6_PAYLOAD_TOO_LARGE",
                f"Payload size {payload_bytes} bytes exceeds max_bytes={int(max_bytes)}",
                details={"payload_bytes": payload_bytes, "max_bytes": int(max_bytes)},
                expiry_s=expiry_s,
                now_s=now_s,
            )

        if required_keys:
            missing = [k for k in required_keys if k not in parsed_payload]
            if missing:
                return _trip(
                    "G6",
                    "G6_PAYLOAD_INVALID",
                    f"Payload missing required key(s): {', '.join(missing)}",
                    details={"missing_keys": missing},
                    expiry_s=expiry_s,
                    now_s=now_s,
                )

    if branch_name is not None and branch_name in set(disallowed_branches):
        return _trip(
            "G6",
            "G6_MERGE_GATE_BLOCKED",
            f"Direct operation on protected branch {branch_name!r} is blocked",
            details={"branch_name": branch_name, "disallowed_branches": list(disallowed_branches)},
            expiry_s=expiry_s,
            now_s=now_s,
        )

    if conflict_probe is not None and conflict_probe.get("has_conflict"):
        return _trip(
            "G6",
            "G6_MERGE_GATE_BLOCKED",
            "Merge gate blocked due to merge-tree conflict",
            details={"conflict_probe": dict(conflict_probe)},
            expiry_s=expiry_s,
            now_s=now_s,
        )

    if gate_exit_codes:
        failing: dict[str, Any] = {}
        for k, v in gate_exit_codes.items():
            if isinstance(v, bool) or not isinstance(v, int):
                failing[k] = repr(v)
            elif v != 0:
                failing[k] = v
        if failing:
            return _trip(
                "G6",
                "G6_MERGE_GATE_BLOCKED",
                f"Merge gate check(s) failed: {failing}",
                details={"failing_gates": failing},
                expiry_s=expiry_s,
                now_s=now_s,
            )

    return _pass(
        "G6",
        "G6_GATE_OK",
        details={
            "payload_bytes": payload_bytes,
            "branch_name": branch_name,
        },
    )


@dataclass(frozen=True)
class CircuitBreakerTransition:
    """Immutable record of a SmartScript circuit-breaker state transition."""

    skill_id: str
    from_state: str
    to_state: str
    reason: str
    timestamp_utc: str
    failure_count: int
    open_cycles: int
    drift_detected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
            "failure_count": self.failure_count,
            "open_cycles": self.open_cycles,
            "drift_detected": self.drift_detected,
        }


@dataclass
class CircuitBreakerPolicy:
    """Configurable thresholds for SmartScriptCircuitBreaker."""

    failure_threshold: int = 3
    cooldown_s: float = 30.0
    half_open_success_threshold: int = 1
    demotion_open_cycles: int = 2
    demote_on_structural_drift: bool = True


class SmartScriptCircuitBreaker:
    """Stateful circuit breaker (`closed` -> `open` -> `half_open` -> `closed` / `demoted`)."""

    def __init__(self, skill_id: str, policy: CircuitBreakerPolicy | None = None) -> None:
        self.skill_id = str(skill_id)
        self.policy = policy if policy is not None else CircuitBreakerPolicy()
        self.state: str = "closed"
        self.consecutive_failures: int = 0
        self.open_cycles: int = 0
        self.half_open_successes: int = 0
        self.opened_at_s: float | None = None
        self.last_failure_reason: str | None = None
        self.transitions: list[CircuitBreakerTransition] = []

    def _record_transition(
        self,
        to_state: str,
        reason: str,
        *,
        now_s: float | None = None,
        drift_detected: bool = False,
    ) -> CircuitBreakerTransition:
        ts = _finite_ts(now_s)
        transition = CircuitBreakerTransition(
            skill_id=self.skill_id,
            from_state=self.state,
            to_state=to_state,
            reason=reason,
            timestamp_utc=_utc_iso(ts),
            failure_count=self.consecutive_failures,
            open_cycles=self.open_cycles,
            drift_detected=drift_detected,
        )
        self.state = to_state
        self.transitions.append(transition)
        return transition

    def allow_execution(self, *, now_s: float | None = None) -> tuple[bool, str]:
        if self.state == "closed":
            return True, "closed"
        if self.state == "demoted":
            return False, "demoted"
        if self.state == "open":
            now = _finite_ts(now_s)
            raw_cooldown = float(self.policy.cooldown_s)
            if math.isnan(raw_cooldown):
                return False, "open_cooldown"
            cooldown = max(0.0, raw_cooldown)
            opened_at = self.opened_at_s
            if opened_at is None or not math.isfinite(float(opened_at)):
                self.half_open_successes = 0
                self._record_transition("half_open", "cooldown_elapsed", now_s=now)
                return True, "half_open_probe"
            opened_at_f = float(opened_at)
            # Recover from backward clock skew instead of staying stuck open.
            if now < opened_at_f:
                self.opened_at_s = now
                opened_at_f = now
            if (now - opened_at_f) >= cooldown:
                self.half_open_successes = 0
                self._record_transition("half_open", "cooldown_elapsed", now_s=now)
                return True, "half_open_probe"
            return False, "open_cooldown"
        if self.state == "half_open":
            return True, "half_open_probe"
        return False, "invalid_state"

    def record_success(self, *, now_s: float | None = None) -> CircuitBreakerTransition | None:
        if self.state == "closed":
            self.consecutive_failures = 0
            return None
        if self.state == "half_open":
            self.half_open_successes += 1
            if self.half_open_successes >= max(1, int(self.policy.half_open_success_threshold)):
                self.consecutive_failures = 0
                self.open_cycles = 0
                self.half_open_successes = 0
                self.opened_at_s = None
                return self._record_transition("closed", "half_open_probe_succeeded", now_s=now_s)
            return None
        return None

    def record_failure(
        self,
        reason: str,
        *,
        structural_drift: bool = False,
        now_s: float | None = None,
    ) -> CircuitBreakerTransition | None:
        if self.state == "demoted":
            return None

        now = _finite_ts(now_s)
        demotion_cycles = max(1, int(self.policy.demotion_open_cycles))
        drift_demote = bool(structural_drift and self.policy.demote_on_structural_drift)

        if self.state == "half_open":
            self.consecutive_failures += 1
            self.open_cycles += 1
            self.last_failure_reason = reason
            if self.open_cycles >= demotion_cycles or drift_demote:
                return self._record_transition(
                    "demoted",
                    reason,
                    now_s=now,
                    drift_detected=structural_drift,
                )
            self.half_open_successes = 0
            self.opened_at_s = now
            return self._record_transition(
                "open",
                reason,
                now_s=now,
                drift_detected=structural_drift,
            )

        if self.state == "closed":
            self.consecutive_failures += 1
            self.last_failure_reason = reason
            failure_threshold = max(1, int(self.policy.failure_threshold))
            if self.consecutive_failures >= failure_threshold or drift_demote:
                self.open_cycles += 1
                if self.open_cycles >= demotion_cycles or (drift_demote and self.policy.demotion_open_cycles <= 1):
                    return self._record_transition(
                        "demoted",
                        reason,
                        now_s=now,
                        drift_detected=structural_drift,
                    )
                self.opened_at_s = now
                return self._record_transition(
                    "open",
                    reason,
                    now_s=now,
                    drift_detected=structural_drift,
                )
            return None

        # state == "open"
        self.last_failure_reason = reason
        if drift_demote:
            return self._record_transition(
                "demoted",
                reason,
                now_s=now,
                drift_detected=structural_drift,
            )
        return None

    def demote(self, reason: str, *, now_s: float | None = None) -> CircuitBreakerTransition:
        self.opened_at_s = None
        self.half_open_successes = 0
        self.last_failure_reason = reason
        return self._record_transition("demoted", reason, now_s=now_s)

    def reset(self, reason: str = "manual_reset", *, now_s: float | None = None) -> CircuitBreakerTransition:
        self.consecutive_failures = 0
        self.open_cycles = 0
        self.half_open_successes = 0
        self.opened_at_s = None
        self.last_failure_reason = None
        return self._record_transition("closed", reason, now_s=now_s)

    def probe_half_open_recovery(
        self,
        probe_fn: Callable[[], Any],
        *,
        now_s: float | None = None,
        backoff_factor: float = 2.0,
        max_cooldown_seconds: float = 3600.0,
        state_path: Path | str | None = None,
    ) -> HalfOpenProbeReceipt:
        from fractalpus.smartscripts.breaker_half_open_probe import (
            probe_breaker_half_open_recovery,
        )

        return probe_breaker_half_open_recovery(
            self,
            probe_fn,
            now_s=now_s,
            backoff_factor=backoff_factor,
            max_cooldown_seconds=max_cooldown_seconds,
            state_path=state_path,
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "state": self.state,
            "consecutive_failures": self.consecutive_failures,
            "open_cycles": self.open_cycles,
            "half_open_successes": self.half_open_successes,
            "opened_at_s": self.opened_at_s,
            "last_failure_reason": self.last_failure_reason,
            "policy": {
                "failure_threshold": self.policy.failure_threshold,
                "cooldown_s": self.policy.cooldown_s,
                "half_open_success_threshold": self.policy.half_open_success_threshold,
                "demotion_open_cycles": self.policy.demotion_open_cycles,
                "demote_on_structural_drift": self.policy.demote_on_structural_drift,
            },
            "transitions": [t.to_dict() for t in self.transitions],
        }


class CircuitBreakerRegistry:
    """Per-skill registry of SmartScriptCircuitBreaker instances."""

    def __init__(self, default_policy: CircuitBreakerPolicy | None = None) -> None:
        self.default_policy = default_policy if default_policy is not None else CircuitBreakerPolicy()
        self._breakers: dict[str, SmartScriptCircuitBreaker] = {}

    def get(
        self,
        skill_id: str,
        *,
        policy: CircuitBreakerPolicy | None = None,
    ) -> SmartScriptCircuitBreaker:
        key = str(skill_id)
        breaker = self._breakers.get(key)
        if breaker is None:
            breaker = SmartScriptCircuitBreaker(
                key,
                policy=policy if policy is not None else self.default_policy,
            )
            self._breakers[key] = breaker
        return breaker

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {skill_id: breaker.snapshot() for skill_id, breaker in sorted(self._breakers.items())}


def _run_self_probe(selected: Sequence[str], *, repo_root: Path) -> dict[str, Any]:
    receipts: dict[str, Any] = {}
    all_ok = True

    if "G1" in selected:
        g1_pass = check_g1_preflight(worktree_path=repo_root)
        g1_trip = check_g1_preflight(worktree_path=repo_root / "__definitely_missing_g1__")
        ok = (
            g1_pass.status == "PASS"
            and g1_trip.status == "TRIP"
            and bool(g1_trip.reason)
            and bool(g1_trip.expiry)
        )
        all_ok = all_ok and ok
        receipts["G1"] = {"ok": ok, "pass": g1_pass.to_dict(), "trip": g1_trip.to_dict()}

    if "G2" in selected:
        tracker = TraceAbortTracker(max_aborts=TRACE_MAX_ABORTS, base_cooldown_s=30.0)
        for _ in range(TRACE_MAX_ABORTS):
            tracker.record_abort(now_s=1000.0)
        g2_trip_bl = check_g2_retry_cause(tracker=tracker, now_s=1005.0)
        tracker.record_success(nested_depth=TRACE_MAX_ABORTS)
        fp = fingerprint_cause("transient timeout on push")
        g2_trip_loop = check_g2_retry_cause(
            tracker=tracker,
            cause_signature="transient timeout on push",
            cause_counts={fp: TRACE_MAX_ABORTS},
            now_s=1010.0,
        )
        g2_pass = check_g2_retry_cause(tracker=tracker, cause_signature="ok", cause_counts={}, now_s=1010.0)
        ok = (
            g2_pass.status == "PASS"
            and g2_trip_bl.status == "TRIP"
            and g2_trip_bl.code == "G2_TRACE_BLACKLISTED"
            and g2_trip_loop.status == "TRIP"
            and g2_trip_loop.code == "G2_CAUSE_LOOP_TRIP"
        )
        all_ok = all_ok and ok
        receipts["G2"] = {
            "ok": ok,
            "pass": g2_pass.to_dict(),
            "trip_blacklisted": g2_trip_bl.to_dict(),
            "trip_cause_loop": g2_trip_loop.to_dict(),
        }

    if "G3" in selected:
        cli_candidate = repo_root / "fractalpus" / "cli.py"
        if cli_candidate.is_file():
            cmds = extract_cli_subcommands(cli_candidate)
            cli_source = str(cli_candidate)
        else:
            with tempfile.TemporaryDirectory() as tmp:
                synth = Path(tmp) / "cli.py"
                synth.write_text(
                    "import argparse\n"
                    "def build_parser():\n"
                    "    p = argparse.ArgumentParser()\n"
                    "    sp = p.add_subparsers()\n"
                    "    sp.add_parser('status')\n"
                    "    return p\n",
                    encoding="utf-8",
                )
                cmds = extract_cli_subcommands(synth)
                cli_source = "synthetic"
        g3_pass = check_g3_freshness_contract(
            payload={"schema": 1},
            required_keys=("schema",),
            timestamp_iso=_utc_iso(1000.0),
            max_age_s=60.0,
            now_s=1010.0,
        )
        g3_missing = check_g3_freshness_contract(payload={}, required_keys=("schema",), now_s=1010.0)
        g3_stale = check_g3_freshness_contract(
            timestamp_iso=_utc_iso(1000.0),
            max_age_s=10.0,
            now_s=1050.0,
        )
        ok = (
            g3_pass.status == "PASS"
            and g3_missing.status == "TRIP"
            and g3_missing.code == "G3_MISSING_KEYS"
            and g3_stale.status == "TRIP"
            and g3_stale.code == "G3_CONTRACT_STALE"
            and isinstance(cmds, list)
        )
        all_ok = all_ok and ok
        receipts["G3"] = {
            "ok": ok,
            "cli_source": cli_source,
            "cli_subcommand_count": len(cmds),
            "pass": g3_pass.to_dict(),
            "trip_missing": g3_missing.to_dict(),
            "trip_stale": g3_stale.to_dict(),
        }

    if "G4" in selected:
        g4_noop = check_g4_author_loop(already_satisfied=True)
        h = fingerprint_diff("diff --git a/x b/x\n+1\n")
        g4_trip = check_g4_author_loop(diff_hashes=(h, h), max_repeats=2)
        ok = (
            g4_noop.status == "VERIFIED_NOOP"
            and g4_noop.exit_code == 0
            and g4_trip.status == "TRIP"
            and g4_trip.code == "G4_AUTHOR_LOOP_TRIP"
        )
        all_ok = all_ok and ok
        receipts["G4"] = {"ok": ok, "noop": g4_noop.to_dict(), "trip": g4_trip.to_dict()}

    if "G5" in selected:
        alive_self = is_pid_alive(os.getpid())
        decoded_bom = decode_log_bytes("hello".encode("utf-16"))
        decoded_nul = decode_log_bytes("world".encode("utf-16-le"))
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lp = tmp_path / "probe.lock"
            contended = False
            with file_lock(lp, timeout_s=0.0):
                try:
                    with file_lock(lp, timeout_s=0.0):
                        pass
                except LockContentionError:
                    contended = True
            # After release, re-acquire should succeed.
            g5_lock_ok = check_g5_worktree_hygiene(lock_path=lp)
            g5_stale = check_g5_worktree_hygiene(lock_pid=999999999)

            git_dir = tmp_path / "repo"
            git_dir.mkdir()
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Fractalpus Probe",
                "GIT_AUTHOR_EMAIL": "probe@example.invalid",
                "GIT_COMMITTER_NAME": "Fractalpus Probe",
                "GIT_COMMITTER_EMAIL": "probe@example.invalid",
            }
            subprocess.run(["git", "init", "-b", "main", str(git_dir)], check=True, capture_output=True, **windows_silent_subprocess_kwargs())
            (git_dir / "f.txt").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(git_dir), "add", "f.txt"], check=True, capture_output=True, **windows_silent_subprocess_kwargs())
            subprocess.run(["git", "-C", str(git_dir), "commit", "-m", "base"], check=True, capture_output=True, env=env, **windows_silent_subprocess_kwargs())
            subprocess.run(["git", "-C", str(git_dir), "checkout", "-b", "clean"], check=True, capture_output=True, **windows_silent_subprocess_kwargs())
            (git_dir / "c.txt").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(git_dir), "add", "c.txt"], check=True, capture_output=True, **windows_silent_subprocess_kwargs())
            subprocess.run(["git", "-C", str(git_dir), "commit", "-m", "clean"], check=True, capture_output=True, env=env, **windows_silent_subprocess_kwargs())
            clean_probe = probe_indexless_merge_tree(git_dir, "main", "clean")

            subprocess.run(["git", "-C", str(git_dir), "checkout", "main"], check=True, capture_output=True, **windows_silent_subprocess_kwargs())
            (git_dir / "f.txt").write_text("main-edit\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(git_dir), "add", "f.txt"], check=True, capture_output=True, **windows_silent_subprocess_kwargs())
            subprocess.run(["git", "-C", str(git_dir), "commit", "-m", "main-edit"], check=True, capture_output=True, env=env, **windows_silent_subprocess_kwargs())
            subprocess.run(["git", "-C", str(git_dir), "checkout", "-b", "conflict", "HEAD~1"], check=True, capture_output=True, **windows_silent_subprocess_kwargs())
            (git_dir / "f.txt").write_text("branch-edit\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(git_dir), "add", "f.txt"], check=True, capture_output=True, **windows_silent_subprocess_kwargs())
            subprocess.run(["git", "-C", str(git_dir), "commit", "-m", "branch-edit"], check=True, capture_output=True, env=env, **windows_silent_subprocess_kwargs())
            conflict_probe = probe_indexless_merge_tree(git_dir, "main", "conflict")

        ok = (
            alive_self is True
            and decoded_bom == "hello"
            and decoded_nul == "world"
            and contended is True
            and g5_lock_ok.status == "PASS"
            and g5_stale.status == "TRIP"
            and g5_stale.code == "G5_STALE_PID_LOCK"
            and clean_probe.get("has_conflict") is False
            and conflict_probe.get("has_conflict") is True
        )
        all_ok = all_ok and ok
        receipts["G5"] = {
            "ok": ok,
            "alive_self": alive_self,
            "decoded_bom": decoded_bom,
            "decoded_nul": decoded_nul,
            "lock_contended": contended,
            "stale_trip": g5_stale.to_dict(),
            "clean_merge_tree": clean_probe,
            "conflict_merge_tree": conflict_probe,
        }

    if "G6" in selected:
        g6_pass = check_g6_payload_merge_gate(raw_payload={"ok": True}, required_keys=("ok",), branch_name="feat/x")
        g6_inv = check_g6_payload_merge_gate(raw_payload="{bad-json")
        outage = TraceAbortTracker(max_aborts=1, base_cooldown_s=30.0)
        outage.record_abort(now_s=1000.0)
        g6_out = check_g6_payload_merge_gate(outage_tracker=outage, now_s=1005.0)
        g6_blk = check_g6_payload_merge_gate(branch_name="main")
        ok = (
            g6_pass.status == "PASS"
            and g6_inv.status == "TRIP"
            and g6_inv.code == "G6_PAYLOAD_INVALID"
            and g6_out.status == "TRIP"
            and g6_out.code == "G6_OUTAGE_OPEN"
            and g6_blk.status == "TRIP"
            and g6_blk.code == "G6_MERGE_GATE_BLOCKED"
        )
        all_ok = all_ok and ok
        receipts["G6"] = {
            "ok": ok,
            "pass": g6_pass.to_dict(),
            "trip_invalid": g6_inv.to_dict(),
            "trip_outage": g6_out.to_dict(),
            "trip_blocked": g6_blk.to_dict(),
        }

    return {"ok": all_ok, "mode": "self_probe", "checks": list(selected), "results": receipts}


def _normalize_checks(raw_checks: Sequence[str]) -> list[str]:
    ordered: list[str] = []
    for item in raw_checks:
        token = item.strip().upper()
        if token == "ALL":
            for b in ("G1", "G2", "G3", "G4", "G5", "G6"):
                if b not in ordered:
                    ordered.append(b)
        elif token in _VALID_BREAKERS:
            if token not in ordered:
                ordered.append(token)
        else:
            raise ValueError(f"Unknown breaker check: {item!r}")
    return ordered


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="G1-G6 SmartScript circuit breakers")
    parser.add_argument("--check", nargs="+", default=["ALL"], help="Breakers to run: G1..G6 or ALL")
    parser.add_argument("--self-probe", action="store_true", help="Run end-to-end self-probe receipts")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("--repo-root", default=".", help="Repository/worktree root path")
    parser.add_argument("--base-ref", default=None, help="Base git ref for G5 merge-tree probe")
    parser.add_argument("--head-ref", default=None, help="Head git ref for G5 merge-tree probe")
    parser.add_argument("--lock-path", default=None, help="Lock path for G5 hygiene check")
    args = parser.parse_args(list(argv) if argv is not None else None)

    selected = _normalize_checks(args.check)
    repo_root = Path(args.repo_root).resolve()

    if args.self_probe:
        report = _run_self_probe(selected, repo_root=repo_root)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["ok"] else 2

    results: dict[str, dict[str, Any]] = {}
    exit_code = 0
    for b in selected:
        if b == "G1":
            res = check_g1_preflight(worktree_path=repo_root)
        elif b == "G2":
            res = check_g2_retry_cause()
        elif b == "G3":
            cli_path = repo_root / "fractalpus" / "cli.py"
            res = check_g3_freshness_contract(cli_path=cli_path if cli_path.is_file() else None)
        elif b == "G4":
            res = check_g4_author_loop()
        elif b == "G5":
            res = check_g5_worktree_hygiene(
                lock_path=args.lock_path,
                repo_root=repo_root if (args.base_ref and args.head_ref) else None,
                base_ref=args.base_ref,
                head_ref=args.head_ref,
            )
        else:
            res = check_g6_payload_merge_gate()
        results[b] = res.to_dict()
        if res.exit_code != 0:
            exit_code = res.exit_code

    print(json.dumps({"ok": exit_code == 0, "checks": selected, "results": results}, indent=2, sort_keys=True))
    return exit_code


def __getattr__(name: str) -> Any:
    """Lazy PEP 562 re-exports to break the ``breakers <-> breaker_half_open_probe`` cycle."""
    if name in ("HalfOpenProbeReceipt", "probe_breaker_half_open_recovery"):
        from fractalpus.smartscripts import breaker_half_open_probe as _probe_mod

        return getattr(_probe_mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    raise SystemExit(main())
