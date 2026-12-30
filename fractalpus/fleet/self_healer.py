"""Fleet self-healer for stale lock reclamation, daemon recovery, and CI flake retries.

Design invariants:
- Fail-closed PID liveness checks: a lockfile is ONLY removed when its owner PID
  is definitively parsed AND definitively dead (``is_pid_alive(pid) is False``).
  Live, unparseable, empty, unreadable, or unverified PIDs are always protected.
- Bounded per-daemon recovery attempts with explicit escalation instead of infinite loops.
- Deterministic CI failures are never retried; only transient infrastructure/network
  flakes within the per-run retry budget trigger retry receipts.
- No global worker concurrency caps are imposed here.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fleet.fleet_manifest import FleetManifest, FleetRepo, load_manifest

DEFAULT_LOCK_GLOBS: tuple[str, ...] = (
    ".git/index.lock",
    ".ops/bus/*.lock",
    ".ops/*.lock",
)

DEFAULT_HEARTBEAT_GLOBS: tuple[str, ...] = (
    ".ops/heartbeats/*.json",
    ".ops/autopilot_heartbeat.json",
    ".ops/heartbeat_supervisor.json",
    ".ops/release_train_heartbeat.json",
)

DEGRADED_DAEMON_STATUSES: frozenset[str] = frozenset({
    "degraded",
    "error",
    "unhealthy",
    "stalled",
    "dead",
    "crashed",
})

_HEARTBEAT_TS_KEYS: tuple[str, ...] = (
    "timestamp_utc",
    "updated_utc",
    "last_heartbeat_utc",
)

_KV_PID_RE = re.compile(r"^\s*pid\s*[:=]\s*(\d+)\s*$", re.IGNORECASE)
_PLAIN_INT_RE = re.compile(r"^\s*(\d+)\s*$")

# Deterministic patterns are checked FIRST so code/test/lint failures are never
# misclassified as transient flakes.
_DETERMINISTIC_CI_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AssertionError", re.compile(r"\bAssertionError\b")),
    ("SyntaxError", re.compile(r"\bSyntaxError\b")),
    ("TypeError", re.compile(r"\bTypeError\b")),
    ("NameError", re.compile(r"\bNameError\b")),
    ("ImportError", re.compile(r"\bImportError\b")),
    ("ModuleNotFoundError", re.compile(r"\bModuleNotFoundError\b")),
    ("IndentationError", re.compile(r"\bIndentationError\b")),
    ("ruff lint error", re.compile(r"\bruff\b.*(?:error|check failed|found \d+ error)", re.IGNORECASE)),
    ("mypy error", re.compile(r"\bmypy\b.*(?:error:|found \d+ error)", re.IGNORECASE)),
    ("pytest failed test summary", re.compile(r"\bFAILED\s+tests/", re.IGNORECASE)),
    ("compilation failed", re.compile(r"\bcompilation failed\b", re.IGNORECASE)),
)

_TRANSIENT_CI_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("connection reset", re.compile(r"connection reset", re.IGNORECASE)),
    ("the hosted runner lost communication", re.compile(r"the hosted runner lost communication", re.IGNORECASE)),
    ("runner lost", re.compile(r"runner lost", re.IGNORECASE)),
    ("502 Bad Gateway", re.compile(r"502\s+bad gateway", re.IGNORECASE)),
    ("503 Service Unavailable", re.compile(r"503\s+service unavailable", re.IGNORECASE)),
    ("504 Gateway Timeout", re.compile(r"504\s+gateway timeout", re.IGNORECASE)),
    ("HTTP 502", re.compile(r"\bHTTP\s*502\b", re.IGNORECASE)),
    ("HTTP 503", re.compile(r"\bHTTP\s*503\b", re.IGNORECASE)),
    ("HTTP 504", re.compile(r"\bHTTP\s*504\b", re.IGNORECASE)),
    ("429 Too Many Requests", re.compile(r"429\s+too many requests", re.IGNORECASE)),
    ("rate limit", re.compile(r"rate\s*limit", re.IGNORECASE)),
    ("ECONNRESET", re.compile(r"\bECONNRESET\b")),
    ("ETIMEDOUT", re.compile(r"\bETIMEDOUT\b")),
    ("temporary failure in name resolution", re.compile(r"temporary failure in name resolution", re.IGNORECASE)),
    ("network is unreachable", re.compile(r"network is unreachable", re.IGNORECASE)),
    ("TLS handshake timeout", re.compile(r"TLS handshake timeout", re.IGNORECASE)),
    ("timed out", re.compile(r"timed out", re.IGNORECASE)),
    ("timeout", re.compile(r"\btimeout\b", re.IGNORECASE)),
)

# Windows API constants
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_ERROR_INVALID_PARAMETER = 87


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_valid_pid(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def parse_lock_pid(content: str) -> int | None:
    """Parse an owner PID from lockfile text.

    Supports:
    - JSON object with ``"pid"`` (positive int, not bool)
    - Key-value line like ``pid=12345`` or ``pid: 12345``
    - Plain positive integer string (e.g. ``"12345"``)
    """
    stripped = content.strip()
    if not stripped:
        return None

    # 1. JSON object with "pid"
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            return None
        if isinstance(data, dict) and _is_valid_pid(data.get("pid")):
            return int(data["pid"])
        return None

    # 2. Plain positive integer string
    match = _PLAIN_INT_RE.match(stripped)
    if match:
        pid = int(match.group(1))
        return pid if pid > 0 else None

    # 3. Key-value line like pid=12345 or pid: 12345
    for line in stripped.splitlines():
        kv_match = _KV_PID_RE.match(line)
        if kv_match:
            pid = int(kv_match.group(1))
            return pid if pid > 0 else None

    return None


def is_pid_alive(pid: int) -> bool | None:
    """Check whether ``pid`` is alive using cross-platform OS primitives.

    Returns:
    - ``True`` if the process is alive (or access is denied — fail-closed).
    - ``False`` if the process is definitively dead.
    - ``None`` if liveness cannot be verified (fail-closed).
    """
    if not _is_valid_pid(pid):
        return None

    if os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                err = ctypes.get_last_error()
                if err == _ERROR_ACCESS_DENIED:
                    return True
                if err == _ERROR_INVALID_PARAMETER:
                    return False
                return None
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                if not ok:
                    return None
                return exit_code.value == _STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, AttributeError, ValueError):
            return None

    # POSIX
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def classify_ci_failure(failure_text: str, exit_code: int | None = None) -> tuple[str, str]:
    """Classify a CI failure as ``'transient'``, ``'deterministic'``, or ``'unknown'``.

    Deterministic patterns are checked before transient patterns so code/test/lint
    failures are never misclassified as transient flakes.
    """
    text = failure_text or ""
    for label, pattern in _DETERMINISTIC_CI_PATTERNS:
        if pattern.search(text):
            return ("deterministic", f"matched deterministic pattern: {label}")

    for label, pattern in _TRANSIENT_CI_PATTERNS:
        if pattern.search(text):
            return ("transient", f"matched transient pattern: {label}")

    if exit_code is not None and exit_code == 0:
        return ("unknown", "exit_code is 0 with no recognized failure pattern")

    return ("unknown", "no recognized transient or deterministic failure pattern")


@dataclass(frozen=True)
class LockRecoveryReceipt:
    """Receipt for a single lockfile inspection/reclamation decision."""

    action: str
    path: str
    pid: int | None
    status: str
    reason: str
    timestamp_utc: str
    fail_closed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DaemonRecoveryReceipt:
    """Receipt for a single daemon heartbeat inspection/recovery decision."""

    repo_name: str
    daemon_name: str
    heartbeat_path: str
    action: str
    status: str
    reason: str
    attempt: int
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CIRecoveryReceipt:
    """Receipt for a single CI failure classification/retry decision."""

    repo_name: str
    run_id: str
    classification: str
    action: str
    status: str
    reason: str
    attempt: int
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RepoHealReceipt:
    """Aggregated healing receipts for a single repository."""

    repo_name: str
    repo_path: str
    locks: tuple[LockRecoveryReceipt, ...] = ()
    daemons: tuple[DaemonRecoveryReceipt, ...] = ()
    ci: tuple[CIRecoveryReceipt, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_name": self.repo_name,
            "repo_path": self.repo_path,
            "locks": [item.to_dict() for item in self.locks],
            "daemons": [item.to_dict() for item in self.daemons],
            "ci": [item.to_dict() for item in self.ci],
        }


@dataclass(frozen=True)
class FleetHealReceipt:
    """Top-level schema-versioned receipt emitted by :class:`FleetSelfHealer`."""

    schema_version: str = "1.0"
    timestamp_utc: str = field(default_factory=_utc_now_iso)
    dry_run: bool = False
    repos: tuple[RepoHealReceipt, ...] = ()
    locks_reclaimed: int = 0
    locks_protected_fail_closed: int = 0
    daemons_recovered: int = 0
    daemons_escalated: int = 0
    ci_retried: int = 0
    ci_skipped_deterministic: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "timestamp_utc": self.timestamp_utc,
            "dry_run": self.dry_run,
            "totals": {
                "locks_reclaimed": self.locks_reclaimed,
                "locks_protected_fail_closed": self.locks_protected_fail_closed,
                "daemons_recovered": self.daemons_recovered,
                "daemons_escalated": self.daemons_escalated,
                "ci_retried": self.ci_retried,
                "ci_skipped_deterministic": self.ci_skipped_deterministic,
            },
            "locks_reclaimed": self.locks_reclaimed,
            "locks_protected_fail_closed": self.locks_protected_fail_closed,
            "daemons_recovered": self.daemons_recovered,
            "daemons_escalated": self.daemons_escalated,
            "ci_retried": self.ci_retried,
            "ci_skipped_deterministic": self.ci_skipped_deterministic,
            "repos": [repo.to_dict() for repo in self.repos],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


def _default_daemon_recovery_handler(
    repo_name: str,
    daemon_name: str,
    heartbeat_path: Path,
    heartbeat_data: dict[str, Any],
) -> bool:
    """Safe default handler that records a recovery request inside the heartbeat file."""
    try:
        updated = dict(heartbeat_data)
        updated["recovery_requested_utc"] = _utc_now_iso()
        updated["recovery_requested_by"] = "fleet_self_healer"
        updated["repo_name"] = repo_name
        updated["daemon_name"] = daemon_name
        heartbeat_path.write_text(json.dumps(updated, indent=2), encoding="utf-8")
        return True
    except OSError:
        return False


class FleetSelfHealer:
    """Self-healer for enrolled fleet repositories."""

    def __init__(
        self,
        *,
        lock_globs: Sequence[str] = DEFAULT_LOCK_GLOBS,
        heartbeat_globs: Sequence[str] = DEFAULT_HEARTBEAT_GLOBS,
        heartbeat_stale_seconds: float = 300.0,
        max_consecutive_recovery_attempts: int = 3,
        max_ci_retries: int = 2,
        daemon_recovery_handler: Callable[[str, str, Path, dict[str, Any]], bool] | None = None,
        ci_retry_handler: Callable[[str, dict[str, Any]], bool] | None = None,
    ) -> None:
        self.lock_globs = tuple(lock_globs)
        self.heartbeat_globs = tuple(heartbeat_globs)
        self.heartbeat_stale_seconds = heartbeat_stale_seconds
        self.max_consecutive_recovery_attempts = max_consecutive_recovery_attempts
        self.max_ci_retries = max_ci_retries
        self.daemon_recovery_handler = daemon_recovery_handler or _default_daemon_recovery_handler
        self.ci_retry_handler = ci_retry_handler
        self._daemon_attempts: dict[tuple[str, str], int] = {}
        self._ci_attempts: dict[tuple[str, str], int] = {}

    def _normalize_targets(
        self,
        targets: FleetManifest | Sequence[FleetRepo | Path | str],
    ) -> list[tuple[str, Path]]:
        if isinstance(targets, FleetManifest):
            result: list[tuple[str, Path]] = []
            for repo in targets.repos:
                if repo.path:
                    result.append((repo.name, Path(repo.path)))
            return result

        result = []
        for item in targets:
            if isinstance(item, FleetRepo):
                if item.path:
                    result.append((item.name, Path(item.path)))
            elif isinstance(item, (Path, str)):
                path = Path(item)
                result.append((path.name or str(path), path))
            else:
                raise TypeError(f"Unsupported target type: {type(item).__name__}")
        return result

    def _iter_unique_files(self, repo_path: Path, globs: tuple[str, ...]) -> list[Path]:
        seen: set[Path] = set()
        found: list[Path] = []
        for pattern in globs:
            for candidate in sorted(repo_path.glob(pattern)):
                if not candidate.is_file():
                    continue
                resolved = candidate.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(candidate)
        return found

    def _heal_locks(self, repo_path: Path, *, dry_run: bool) -> list[LockRecoveryReceipt]:
        receipts: list[LockRecoveryReceipt] = []
        for lock_path in self._iter_unique_files(repo_path, self.lock_globs):
            now = _utc_now_iso()
            try:
                content = lock_path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                receipts.append(
                    LockRecoveryReceipt(
                        action="skip_live_or_unverified_lock",
                        path=str(lock_path),
                        pid=None,
                        status="protected",
                        reason=f"unreadable lockfile (fail-closed): {exc}",
                        timestamp_utc=now,
                        fail_closed=True,
                    )
                )
                continue

            pid = parse_lock_pid(content)
            if pid is None:
                receipts.append(
                    LockRecoveryReceipt(
                        action="skip_live_or_unverified_lock",
                        path=str(lock_path),
                        pid=None,
                        status="protected",
                        reason="missing or unparseable owner PID (fail-closed)",
                        timestamp_utc=now,
                        fail_closed=True,
                    )
                )
                continue

            alive = is_pid_alive(pid)
            if alive is True:
                receipts.append(
                    LockRecoveryReceipt(
                        action="skip_live_or_unverified_lock",
                        path=str(lock_path),
                        pid=pid,
                        status="protected",
                        reason=f"owner PID {pid} is alive (fail-closed)",
                        timestamp_utc=now,
                        fail_closed=True,
                    )
                )
                continue
            if alive is None:
                receipts.append(
                    LockRecoveryReceipt(
                        action="skip_live_or_unverified_lock",
                        path=str(lock_path),
                        pid=pid,
                        status="protected",
                        reason=f"owner PID {pid} liveness unverified (fail-closed)",
                        timestamp_utc=now,
                        fail_closed=True,
                    )
                )
                continue

            # Definitively dead PID
            if dry_run:
                receipts.append(
                    LockRecoveryReceipt(
                        action="remove_stale_lock",
                        path=str(lock_path),
                        pid=pid,
                        status="dry_run",
                        reason=f"would remove stale lock owned by dead PID {pid}",
                        timestamp_utc=now,
                        fail_closed=False,
                    )
                )
                continue

            try:
                lock_path.unlink()
                receipts.append(
                    LockRecoveryReceipt(
                        action="remove_stale_lock",
                        path=str(lock_path),
                        pid=pid,
                        status="reclaimed",
                        reason=f"removed stale lock owned by dead PID {pid}",
                        timestamp_utc=now,
                        fail_closed=False,
                    )
                )
            except OSError as exc:
                receipts.append(
                    LockRecoveryReceipt(
                        action="remove_stale_lock",
                        path=str(lock_path),
                        pid=pid,
                        status="failed",
                        reason=f"failed to remove stale lock for dead PID {pid}: {exc}",
                        timestamp_utc=now,
                        fail_closed=False,
                    )
                )
        return receipts

    def _detect_daemon_degradation(self, data: dict[str, Any]) -> str | None:
        status = str(data.get("status", "")).strip().lower()
        if status in DEGRADED_DAEMON_STATUSES:
            return f"daemon status is '{status}'"

        pid = data.get("pid")
        if _is_valid_pid(pid) and is_pid_alive(int(pid)) is False:
            return f"daemon PID {pid} is dead"

        now_dt = datetime.now(timezone.utc)
        for key in _HEARTBEAT_TS_KEYS:
            raw_ts = data.get(key)
            if raw_ts is None:
                continue
            ts = _parse_iso_utc(raw_ts)
            if ts is not None:
                age = (now_dt - ts).total_seconds()
                if age > self.heartbeat_stale_seconds:
                    return f"heartbeat '{key}' is stale ({age:.1f}s > {self.heartbeat_stale_seconds:.1f}s)"
                break
        return None

    def _heal_daemons(
        self,
        repo_name: str,
        repo_path: Path,
        *,
        dry_run: bool,
    ) -> list[DaemonRecoveryReceipt]:
        receipts: list[DaemonRecoveryReceipt] = []
        for hb_path in self._iter_unique_files(repo_path, self.heartbeat_globs):
            now = _utc_now_iso()
            try:
                data = json.loads(hb_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue

            daemon_name = str(data.get("daemon_name") or data.get("name") or hb_path.stem)
            reason = self._detect_daemon_degradation(data)
            key = (repo_name, daemon_name)
            if reason is None:
                self._daemon_attempts[key] = 0
                continue

            attempt = self._daemon_attempts.get(key, 0) + 1
            if attempt > self.max_consecutive_recovery_attempts:
                self._daemon_attempts[key] = attempt
                receipts.append(
                    DaemonRecoveryReceipt(
                        repo_name=repo_name,
                        daemon_name=daemon_name,
                        heartbeat_path=str(hb_path),
                        action="escalate_daemon",
                        status="escalated",
                        reason=(
                            f"{reason}; exceeded max_consecutive_recovery_attempts "
                            f"({self.max_consecutive_recovery_attempts})"
                        ),
                        attempt=attempt,
                        timestamp_utc=now,
                    )
                )
                continue

            if dry_run:
                receipts.append(
                    DaemonRecoveryReceipt(
                        repo_name=repo_name,
                        daemon_name=daemon_name,
                        heartbeat_path=str(hb_path),
                        action="recover_daemon",
                        status="dry_run",
                        reason=f"would attempt recovery: {reason}",
                        attempt=attempt,
                        timestamp_utc=now,
                    )
                )
                continue

            self._daemon_attempts[key] = attempt
            try:
                ok = bool(self.daemon_recovery_handler(repo_name, daemon_name, hb_path, data))
            except Exception as exc:  # noqa: BLE001 - isolate pluggable handler errors into receipts
                receipts.append(
                    DaemonRecoveryReceipt(
                        repo_name=repo_name,
                        daemon_name=daemon_name,
                        heartbeat_path=str(hb_path),
                        action="recover_daemon",
                        status="failed",
                        reason=f"{reason}; recovery handler raised {type(exc).__name__}: {exc}",
                        attempt=attempt,
                        timestamp_utc=now,
                    )
                )
                continue

            if ok:
                receipts.append(
                    DaemonRecoveryReceipt(
                        repo_name=repo_name,
                        daemon_name=daemon_name,
                        heartbeat_path=str(hb_path),
                        action="recover_daemon",
                        status="recovered",
                        reason=reason,
                        attempt=attempt,
                        timestamp_utc=now,
                    )
                )
            else:
                receipts.append(
                    DaemonRecoveryReceipt(
                        repo_name=repo_name,
                        daemon_name=daemon_name,
                        heartbeat_path=str(hb_path),
                        action="recover_daemon",
                        status="failed",
                        reason=f"{reason}; recovery handler returned False",
                        attempt=attempt,
                        timestamp_utc=now,
                    )
                )
        return receipts

    def _heal_ci_failures(
        self,
        repo_name: str,
        failures: Sequence[dict[str, Any]],
        *,
        dry_run: bool,
    ) -> list[CIRecoveryReceipt]:
        receipts: list[CIRecoveryReceipt] = []
        for entry in failures:
            now = _utc_now_iso()
            run_id = str(entry.get("run_id", "unknown"))
            failure_text = str(entry.get("failure_text") or entry.get("log") or entry.get("error") or "")
            exit_code = entry.get("exit_code")
            if exit_code is not None and not isinstance(exit_code, int):
                exit_code = None

            classification, reason = classify_ci_failure(failure_text, exit_code=exit_code)
            if classification == "deterministic":
                receipts.append(
                    CIRecoveryReceipt(
                        repo_name=repo_name,
                        run_id=run_id,
                        classification=classification,
                        action="skip_retry",
                        status="skipped_deterministic",
                        reason=reason,
                        attempt=0,
                        timestamp_utc=now,
                    )
                )
                continue

            if classification != "transient":
                receipts.append(
                    CIRecoveryReceipt(
                        repo_name=repo_name,
                        run_id=run_id,
                        classification=classification,
                        action="skip_retry",
                        status="skipped_unknown",
                        reason=reason,
                        attempt=0,
                        timestamp_utc=now,
                    )
                )
                continue

            key = (repo_name, run_id)
            attempt = self._ci_attempts.get(key, 0) + 1
            if attempt > self.max_ci_retries:
                receipts.append(
                    CIRecoveryReceipt(
                        repo_name=repo_name,
                        run_id=run_id,
                        classification=classification,
                        action="skip_retry",
                        status="retry_budget_exhausted",
                        reason=f"{reason}; exceeded max_ci_retries ({self.max_ci_retries})",
                        attempt=attempt,
                        timestamp_utc=now,
                    )
                )
                continue

            if dry_run:
                receipts.append(
                    CIRecoveryReceipt(
                        repo_name=repo_name,
                        run_id=run_id,
                        classification=classification,
                        action="retry_ci",
                        status="dry_run",
                        reason=f"would retry transient failure: {reason}",
                        attempt=attempt,
                        timestamp_utc=now,
                    )
                )
                continue

            self._ci_attempts[key] = attempt
            if self.ci_retry_handler is None:
                receipts.append(
                    CIRecoveryReceipt(
                        repo_name=repo_name,
                        run_id=run_id,
                        classification=classification,
                        action="retry_ci",
                        status="retried",
                        reason=reason,
                        attempt=attempt,
                        timestamp_utc=now,
                    )
                )
                continue

            try:
                ok = bool(self.ci_retry_handler(repo_name, entry))
                status = "retried" if ok else "retry_failed"
                full_reason = reason if ok else f"{reason}; ci_retry_handler returned False"
            except Exception as exc:  # noqa: BLE001 - isolate pluggable handler errors into receipts
                status = "retry_failed"
                full_reason = f"{reason}; ci_retry_handler raised {type(exc).__name__}: {exc}"

            receipts.append(
                CIRecoveryReceipt(
                    repo_name=repo_name,
                    run_id=run_id,
                    classification=classification,
                    action="retry_ci",
                    status=status,
                    reason=full_reason,
                    attempt=attempt,
                    timestamp_utc=now,
                )
            )
        return receipts

    def heal_fleet(
        self,
        targets: FleetManifest | Sequence[FleetRepo | Path | str],
        *,
        ci_failures: dict[str, Sequence[dict[str, Any]]] | None = None,
        dry_run: bool = False,
    ) -> FleetHealReceipt:
        """Run lock reclamation, daemon recovery, and CI flake handling across ``targets``."""
        normalized = self._normalize_targets(targets)
        ci_map = ci_failures or {}

        repo_receipts: list[RepoHealReceipt] = []
        locks_reclaimed = 0
        locks_protected_fail_closed = 0
        daemons_recovered = 0
        daemons_escalated = 0
        ci_retried = 0
        ci_skipped_deterministic = 0

        for repo_name, repo_path in normalized:
            lock_receipts = self._heal_locks(repo_path, dry_run=dry_run) if repo_path.exists() else []
            daemon_receipts = (
                self._heal_daemons(repo_name, repo_path, dry_run=dry_run)
                if repo_path.exists()
                else []
            )
            ci_receipts = self._heal_ci_failures(
                repo_name,
                ci_map.get(repo_name, ()),
                dry_run=dry_run,
            )

            for lr in lock_receipts:
                if lr.status == "reclaimed":
                    locks_reclaimed += 1
                if lr.fail_closed and lr.status == "protected":
                    locks_protected_fail_closed += 1

            for dr in daemon_receipts:
                if dr.status == "recovered":
                    daemons_recovered += 1
                elif dr.status == "escalated":
                    daemons_escalated += 1

            for cr in ci_receipts:
                if cr.status == "retried":
                    ci_retried += 1
                elif cr.status == "skipped_deterministic":
                    ci_skipped_deterministic += 1

            repo_receipts.append(
                RepoHealReceipt(
                    repo_name=repo_name,
                    repo_path=str(repo_path),
                    locks=tuple(lock_receipts),
                    daemons=tuple(daemon_receipts),
                    ci=tuple(ci_receipts),
                )
            )

        return FleetHealReceipt(
            schema_version="1.0",
            timestamp_utc=_utc_now_iso(),
            dry_run=dry_run,
            repos=tuple(repo_receipts),
            locks_reclaimed=locks_reclaimed,
            locks_protected_fail_closed=locks_protected_fail_closed,
            daemons_recovered=daemons_recovered,
            daemons_escalated=daemons_escalated,
            ci_retried=ci_retried,
            ci_skipped_deterministic=ci_skipped_deterministic,
        )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for fleet self-healing."""
    parser = argparse.ArgumentParser(description="Fractalpus Fleet Self-Healer")
    parser.add_argument("--manifest", type=str, default=None, help="Path to fleet manifest JSON/YAML")
    parser.add_argument(
        "--repo",
        action="append",
        default=[],
        help="Path to a repository root (repeatable)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Inspect without mutating locks/daemons/CI")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON receipt output")
    args = parser.parse_args(argv)

    targets: FleetManifest | list[Path]
    if args.manifest:
        targets = load_manifest(args.manifest)
    elif args.repo:
        targets = [Path(r) for r in args.repo]
    else:
        parser.error("Provide at least one of --manifest or --repo")
        return 2

    healer = FleetSelfHealer()
    receipt = healer.heal_fleet(targets, dry_run=args.dry_run)

    if args.as_json:
        print(receipt.to_json(indent=2))
    else:
        print(
            f"FleetSelfHealer dry_run={receipt.dry_run} "
            f"locks_reclaimed={receipt.locks_reclaimed} "
            f"locks_protected={receipt.locks_protected_fail_closed} "
            f"daemons_recovered={receipt.daemons_recovered} "
            f"daemons_escalated={receipt.daemons_escalated} "
            f"ci_retried={receipt.ci_retried} "
            f"ci_skipped_deterministic={receipt.ci_skipped_deterministic}"
        )
    return 0


__all__ = [
    "DEFAULT_HEARTBEAT_GLOBS",
    "DEFAULT_LOCK_GLOBS",
    "DEGRADED_DAEMON_STATUSES",
    "CIRecoveryReceipt",
    "DaemonRecoveryReceipt",
    "FleetHealReceipt",
    "FleetSelfHealer",
    "LockRecoveryReceipt",
    "RepoHealReceipt",
    "classify_ci_failure",
    "is_pid_alive",
    "main",
    "parse_lock_pid",
]


if __name__ == "__main__":
    raise SystemExit(main())
