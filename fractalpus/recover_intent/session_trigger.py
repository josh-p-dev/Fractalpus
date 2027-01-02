"""Autonomic ``recover-intent`` SessionStart trigger with Bucket-A read-only airlock.

Evaluates ``UnminedIntentTriggerV1`` via
``fractalpus.intent_archaeology.harvesters.detect_unmined_repo_intent`` and, when
unmined repo-scoped prompt history is detected, either runs a read-only
synchronous harvest or dispatches a detached headless background harvest without
ever mutating git-tracked files or exposing raw unredacted prompts outside
``.ops/intent_archaeology/``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.intent_archaeology.airgap import ensure_airgap_exclude
from fractalpus.intent_archaeology.harvesters import (
    detect_unmined_repo_intent,
    harvest_repo_prompts,
)
from fractalpus.recover_intent.intent_drift_receipt import (
    IntentDriftReceiptV1,
    emit_intent_drift_receipt,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

AUTO_TRIGGER_LOCK_REL_PATH = Path(".ops") / "intent_archaeology" / "auto_trigger_lock.json"
DEFAULT_DEBOUNCE_SECONDS: float = 300.0


@dataclass(frozen=True)
class RecoverIntentAutoTriggerReceiptV1:
    """Structured receipt for autonomic ``recover-intent`` SessionStart evaluation."""

    ok: bool
    triggered: bool
    reason: str
    mode: str
    unmined_sessions_detected: int
    airlocked_read_only: bool
    pid: int | None
    debounced: bool
    elapsed_ms: float
    harnesses_detected: tuple[str, ...] = ()
    unmined_fingerprint: str = ""
    cache_bypassed: bool = False
    cache_hit: bool = False
    airgap_verified: bool = False
    airgap_status: str = "not_checked"
    schema_version: str = "RecoverIntentAutoTriggerReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "triggered": self.triggered,
            "reason": self.reason,
            "mode": self.mode,
            "unmined_sessions_detected": self.unmined_sessions_detected,
            "airlocked_read_only": self.airlocked_read_only,
            "pid": self.pid,
            "debounced": self.debounced,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "harnesses_detected": list(self.harnesses_detected),
            "unmined_fingerprint": self.unmined_fingerprint,
            "cache_bypassed": self.cache_bypassed,
            "cache_hit": self.cache_hit,
            "airgap_verified": self.airgap_verified,
            "airgap_status": self.airgap_status,
        }


def _read_lock(lock_path: Path) -> dict[str, Any] | None:
    if not lock_path.is_file():
        return None
    try:
        raw = json.loads(lock_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _check_debounced(
    lock_path: Path,
    *,
    now_epoch: float,
    debounce_seconds: float,
) -> tuple[bool, int | None]:
    if debounce_seconds <= 0.0:
        return False, None
    lock_data = _read_lock(lock_path)
    if not lock_data:
        return False, None
    raw_ts = lock_data.get("triggered_at_epoch")
    try:
        last_epoch = float(raw_ts)
    except (TypeError, ValueError):
        return False, None
    if (now_epoch - last_epoch) < debounce_seconds:
        raw_pid = lock_data.get("pid")
        pid = int(raw_pid) if isinstance(raw_pid, int) else None
        return True, pid
    return False, None


def _compute_unmined_fingerprint(
    unmined_sessions: int,
    harnesses: tuple[str, ...],
    trigger: Any,
) -> str:
    """Compute a deterministic SHA-256 fingerprint for the unmined session set."""
    payload: dict[str, Any] = {
        "unmined_sessions": int(unmined_sessions),
        "harnesses": sorted(harnesses),
    }
    session_ids = getattr(trigger, "session_ids", None)
    if session_ids is not None:
        payload["session_ids"] = sorted(str(sid) for sid in session_ids)
    newest_mtime = getattr(trigger, "newest_mtime_epoch", None)
    if newest_mtime is not None:
        payload["newest_mtime_epoch"] = newest_mtime
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _write_lock(
    lock_path: Path,
    *,
    now_epoch: float,
    mode: str,
    pid: int | None,
    unmined_sessions: int,
    harnesses: tuple[str, ...],
    unmined_fingerprint: str = "",
) -> None:
    payload: dict[str, Any] = {
        "schema_version": "RecoverIntentAutoTriggerLockV1",
        "triggered_at_epoch": now_epoch,
        "triggered_at_utc": datetime.fromtimestamp(now_epoch, tz=timezone.utc).isoformat(),
        "mode": mode,
        "pid": pid,
        "unmined_sessions_detected": unmined_sessions,
        "harnesses_detected": list(harnesses),
        "unmined_fingerprint": unmined_fingerprint,
        "airlocked_read_only": True,
    }
    _atomic_write_json(lock_path, payload)


def evaluate_and_trigger_recover_intent(
    repo_root: str | Path,
    *,
    mode: str = "background",
    hook_mode: bool = True,
    use_cache: bool = True,
    write_cache: bool = False,
    time_budget_ms: float = 20.0,
    debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
    dedup_identical_fingerprint: bool = True,
    extra_roots: Mapping[str, Any] | None = None,
) -> RecoverIntentAutoTriggerReceiptV1:
    """Evaluate unmined repo intent and trigger Bucket-A airlocked harvest if needed.

    Args:
        repo_root: Repository root to inspect.
        mode: ``"background"`` (detached headless subprocess) or ``"sync_harvest"``
            (synchronous read-only harvest for CLI/testing).
        hook_mode: Passed to ``detect_unmined_repo_intent``.
        use_cache: Whether to consult ``.ops/intent_archaeology/detect_cache.json``.
        write_cache: Whether to refresh ``detect_cache.json`` on probe.
        time_budget_ms: Probe budget in milliseconds.
        debounce_seconds: Cooldown window for ``auto_trigger_lock.json``.
        dedup_identical_fingerprint: Skip re-triggering when the unmined session
            fingerprint matches the last recorded lock entry.
        extra_roots: Optional override mapping of harness roots (for testing).
    """
    t0 = time.perf_counter()
    resolved_root = Path(repo_root).resolve()
    normalized_mode = str(mode or "background").strip().lower()
    if normalized_mode not in ("background", "sync_harvest"):
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return RecoverIntentAutoTriggerReceiptV1(
            ok=False,
            triggered=False,
            reason=f"invalid_mode:{normalized_mode}",
            mode=normalized_mode,
            unmined_sessions_detected=0,
            airlocked_read_only=True,
            pid=None,
            debounced=False,
            elapsed_ms=elapsed_ms,
        )

    trigger = detect_unmined_repo_intent(
        resolved_root,
        extra_roots=extra_roots,
        time_budget_ms=time_budget_ms,
        hook_mode=hook_mode,
        use_cache=use_cache,
        write_cache=write_cache,
    )
    unmined_sessions = int(getattr(trigger, "unmined_sessions_detected", 0))
    harnesses = tuple(str(h) for h in getattr(trigger, "harnesses_detected", ()))
    cache_bypassed = not use_cache
    cache_hit = bool(getattr(trigger, "cache_hit", False))

    if not getattr(trigger, "should_trigger", False):
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return RecoverIntentAutoTriggerReceiptV1(
            ok=True,
            triggered=False,
            reason=str(getattr(trigger, "reason", "") or "no_unmined_intent"),
            mode="noop",
            unmined_sessions_detected=unmined_sessions,
            airlocked_read_only=True,
            pid=None,
            debounced=False,
            elapsed_ms=elapsed_ms,
            harnesses_detected=harnesses,
            cache_bypassed=cache_bypassed,
            cache_hit=cache_hit,
            airgap_verified=False,
            airgap_status="not_required",
        )

    lock_path = resolved_root / AUTO_TRIGGER_LOCK_REL_PATH
    now_epoch = time.time()
    current_fingerprint = _compute_unmined_fingerprint(
        unmined_sessions,
        harnesses,
        trigger,
    )
    lock_data = _read_lock(lock_path)
    if (
        dedup_identical_fingerprint
        and current_fingerprint
        and unmined_sessions > 0
        and lock_data
        and lock_data.get("unmined_fingerprint") == current_fingerprint
    ):
        raw_pid = lock_data.get("pid")
        prev_pid = int(raw_pid) if isinstance(raw_pid, int) else None
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return RecoverIntentAutoTriggerReceiptV1(
            ok=True,
            triggered=False,
            reason="dedup_identical_unmined_set",
            mode="deduplicated",
            unmined_sessions_detected=unmined_sessions,
            airlocked_read_only=True,
            pid=prev_pid,
            debounced=True,
            elapsed_ms=elapsed_ms,
            harnesses_detected=harnesses,
            unmined_fingerprint=current_fingerprint,
            cache_bypassed=cache_bypassed,
            cache_hit=cache_hit,
            airgap_verified=False,
            airgap_status="not_required",
        )

    is_debounced, prev_pid = _check_debounced(
        lock_path,
        now_epoch=now_epoch,
        debounce_seconds=debounce_seconds,
    )
    if is_debounced:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return RecoverIntentAutoTriggerReceiptV1(
            ok=True,
            triggered=False,
            reason="debounced_recent_trigger",
            mode="debounced",
            unmined_sessions_detected=unmined_sessions,
            airlocked_read_only=True,
            pid=prev_pid,
            debounced=True,
            elapsed_ms=elapsed_ms,
            harnesses_detected=harnesses,
            unmined_fingerprint=current_fingerprint,
            cache_bypassed=cache_bypassed,
            cache_hit=cache_hit,
            airgap_verified=False,
            airgap_status="not_required",
        )

    # Enforce Bucket-A read-only airlock fail-closed before writing lock or harvesting.
    airgap_receipt = ensure_airgap_exclude(
        resolved_root,
        probe_filename="auto_trigger_lock.json",
        create_dir=True,
    )
    airgap_status = str(airgap_receipt.status)
    airgap_verified = bool(airgap_receipt.git_check_ignore_passed)

    if normalized_mode == "sync_harvest":
        # Bucket-A read-only harvest: never mutates git-tracked files and never
        # leaks raw unredacted prompts outside .ops/intent_archaeology/.
        harvest_repo_prompts(resolved_root, extra_roots=extra_roots)
        _write_lock(
            lock_path,
            now_epoch=now_epoch,
            mode="sync_harvest",
            pid=None,
            unmined_sessions=unmined_sessions,
            harnesses=harnesses,
            unmined_fingerprint=current_fingerprint,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return RecoverIntentAutoTriggerReceiptV1(
            ok=True,
            triggered=True,
            reason="sync_harvest_completed",
            mode="sync_harvest",
            unmined_sessions_detected=unmined_sessions,
            airlocked_read_only=True,
            pid=None,
            debounced=False,
            elapsed_ms=elapsed_ms,
            harnesses_detected=harnesses,
            unmined_fingerprint=current_fingerprint,
            cache_bypassed=cache_bypassed,
            cache_hit=cache_hit,
            airgap_verified=airgap_verified,
            airgap_status=airgap_status,
        )

    # Background detached headless dispatch (Windows CREATE_NO_WINDOW safe).
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "fractalpus",
        "recover-intent",
        "harvest",
        "--repo-root",
        str(resolved_root),
        "--json",
    ]
    popen_kwargs = windows_silent_subprocess_kwargs()
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(resolved_root),
        **popen_kwargs,
    )
    _write_lock(
        lock_path,
        now_epoch=now_epoch,
        mode="background",
        pid=proc.pid,
        unmined_sessions=unmined_sessions,
        harnesses=harnesses,
        unmined_fingerprint=current_fingerprint,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return RecoverIntentAutoTriggerReceiptV1(
        ok=True,
        triggered=True,
        reason="background_harvest_dispatched",
        mode="background",
        unmined_sessions_detected=unmined_sessions,
        airlocked_read_only=True,
        pid=proc.pid,
        debounced=False,
        elapsed_ms=elapsed_ms,
        harnesses_detected=harnesses,
        unmined_fingerprint=current_fingerprint,
        cache_bypassed=cache_bypassed,
        cache_hit=cache_hit,
        airgap_verified=airgap_verified,
        airgap_status=airgap_status,
    )


def maybe_trigger_recover_intent_on_session_start(
    repo_root: str | Path,
    *,
    hook_mode: bool = True,
    spawn_background: bool = True,
    debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
    dedup_identical_fingerprint: bool = True,
    time_budget_ms: float = 20.0,
    use_cache: bool = True,
    write_cache: bool = False,
    extra_roots: Mapping[str, Any] | None = None,
) -> RecoverIntentAutoTriggerReceiptV1:
    """Strictly fail-open SessionStart hook adapter for autonomic ``recover-intent``."""
    t0 = time.perf_counter()
    try:
        mode = "background" if spawn_background else "sync_harvest"
        return evaluate_and_trigger_recover_intent(
            repo_root,
            mode=mode,
            hook_mode=hook_mode,
            use_cache=use_cache,
            write_cache=write_cache,
            time_budget_ms=time_budget_ms,
            debounce_seconds=debounce_seconds,
            dedup_identical_fingerprint=dedup_identical_fingerprint,
            extra_roots=extra_roots,
        )
    except Exception as exc:  # noqa: BLE001 - SessionStart hooks must be fail-open
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return RecoverIntentAutoTriggerReceiptV1(
            ok=False,
            triggered=False,
            reason=f"fail_open_error:{type(exc).__name__}:{exc}",
            mode="error",
            unmined_sessions_detected=0,
            airlocked_read_only=True,
            pid=None,
            debounced=False,
            elapsed_ms=elapsed_ms,
        )


_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"',;)\]}]+")
_MAC_HOME_RE = re.compile(r"/Users/[^\s\"',;)\]}]+")
_LINUX_HOME_RE = re.compile(r"/home/[^\s\"',;)\]}]+")
_BEARER_RE = re.compile(r"(Bearer)\s+[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE)
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{12,}|gho_[A-Za-z0-9]{12,}"
    r"|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9\-]{10,}|AIza[0-9A-Za-z_\-]{20,})\b"
)
_KV_SECRET_RE = re.compile(
    r"\b(api[_-]?key|token|secret|password)\s*([:=])\s*['\"]?([^\s'\",;]{6,})['\"]?",
    re.IGNORECASE,
)
_TOKEN_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}")
_DEFAULT_STOPWORDS = frozenset(
    {
        "this",
        "that",
        "with",
        "from",
        "into",
        "when",
        "then",
        "only",
        "must",
        "should",
        "have",
        "will",
        "your",
        "their",
        "about",
        "after",
        "before",
        "keep",
        "make",
        "ensure",
        "using",
    }
)


def _redact_text(text: str) -> str:
    """Redact machine-local host paths and common secret patterns."""
    if not text:
        return ""
    redacted = _WIN_PATH_RE.sub("<LOCAL_PATH>", text)
    redacted = _MAC_HOME_RE.sub("<LOCAL_PATH>", redacted)
    redacted = _LINUX_HOME_RE.sub("<LOCAL_PATH>", redacted)
    redacted = _BEARER_RE.sub(r"\1 <REDACTED>", redacted)
    redacted = _SECRET_TOKEN_RE.sub("<REDACTED_SECRET>", redacted)
    redacted = _KV_SECRET_RE.sub(r"\1\2<REDACTED_SECRET>", redacted)
    return redacted


@dataclass(frozen=True)
class StaleGoalV1:
    """Structured stale-goal finding surfaced by deterministic drift scoring."""

    goal_id: str
    statement: str
    reason: str
    age_days: float | None
    missing_paths: tuple[str, ...] = ()
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal_id": self.goal_id,
            "statement": _redact_text(self.statement),
            "reason": self.reason,
            "age_days": round(self.age_days, 2) if self.age_days is not None else None,
            "missing_paths": [_redact_text(p) for p in self.missing_paths],
            "evidence": _redact_text(self.evidence),
        }


@dataclass(frozen=True)
class DriftFindingV1:
    """Per-goal intent-vs-code drift scoring entry."""

    goal_id: str
    status: str
    score: float
    referenced_paths: tuple[str, ...] = ()
    missing_paths: tuple[str, ...] = ()
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal_id": self.goal_id,
            "status": self.status,
            "score": round(self.score, 4),
            "referenced_paths": [_redact_text(p) for p in self.referenced_paths],
            "missing_paths": [_redact_text(p) for p in self.missing_paths],
            "evidence": _redact_text(self.evidence),
        }


@dataclass(frozen=True)
class DriftReportV1:
    """Deterministic intent-vs-code drift and stale-goal report."""

    ok: bool
    repo_root_label: str
    overall_drift_score: float
    goals_evaluated: int
    aligned_count: int
    drifted_count: int
    stale_goals: tuple[StaleGoalV1, ...] = ()
    findings: tuple[DriftFindingV1, ...] = ()
    files_scanned: int = 0
    bytes_read: int = 0
    truncated_files: int = 0
    drift_receipt: dict[str, Any] | None = None
    schema_version: str = "DriftReportV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "repo_root_label": _redact_text(self.repo_root_label),
            "overall_drift_score": round(self.overall_drift_score, 4),
            "goals_evaluated": self.goals_evaluated,
            "aligned_count": self.aligned_count,
            "drifted_count": self.drifted_count,
            "stale_goals": [g.to_dict() for g in self.stale_goals],
            "findings": [f.to_dict() for f in self.findings],
            "files_scanned": self.files_scanned,
            "bytes_read": self.bytes_read,
            "truncated_files": self.truncated_files,
            "drift_receipt": self.drift_receipt,
        }


def _parse_iso_epoch(raw: Any) -> float | None:
    if isinstance(raw, (int, float)):
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _load_mission_items(resolved_root: Path) -> list[dict[str, Any]]:
    mission_path = resolved_root / ".ops" / "MISSION.json"
    if not mission_path.is_file():
        return []
    try:
        raw = json.loads(mission_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict):
        return []
    items: list[dict[str, Any]] = []
    if isinstance(raw.get("goals"), list):
        for idx, entry in enumerate(raw["goals"]):
            if isinstance(entry, dict):
                merged = dict(entry)
                merged.setdefault("goal_id", str(entry.get("id") or f"mission-goal-{idx + 1}"))
                merged.setdefault("status", raw.get("status", "active"))
                merged.setdefault("superseded_by", raw.get("superseded_by"))
                merged.setdefault("updated_at", raw.get("updated_at") or raw.get("created_at"))
                items.append(merged)
    elif raw.get("mission") or raw.get("goal") or raw.get("title") or raw.get("summary"):
        items.append(
            {
                "goal_id": str(raw.get("id") or "mission-root"),
                "statement": str(
                    raw.get("mission")
                    or raw.get("goal")
                    or raw.get("title")
                    or raw.get("summary")
                ),
                "paths": raw.get("target_paths") or raw.get("paths") or [],
                "status": str(raw.get("status") or "active"),
                "superseded_by": raw.get("superseded_by"),
                "updated_at": raw.get("updated_at") or raw.get("created_at"),
            }
        )
    return items


def _read_bounded_corpus(
    resolved_root: Path,
    candidate_paths: Sequence[str],
    *,
    max_files: int,
    max_bytes_per_file: int,
) -> tuple[str, int, int, int]:
    """Read up to ``max_files`` files, reading at most ``max_bytes_per_file`` bytes each."""
    file_limit = max(0, int(max_files))
    byte_limit = max(0, int(max_bytes_per_file))
    chunks: list[str] = []
    files_scanned = 0
    bytes_read = 0
    truncated_files = 0
    seen: set[Path] = set()

    for rel in candidate_paths:
        if files_scanned >= file_limit:
            break
        target = (resolved_root / rel).resolve()
        try:
            target.relative_to(resolved_root)
        except ValueError:
            continue
        if target in seen or not target.is_file():
            continue
        seen.add(target)
        try:
            with target.open("rb") as handle:
                data = handle.read(byte_limit + 1)
        except OSError:
            continue
        if len(data) > byte_limit:
            truncated_files += 1
            data = data[:byte_limit]
        files_scanned += 1
        bytes_read += len(data)
        chunks.append(data.decode("utf-8", errors="ignore").lower())

    return "\n".join(chunks), files_scanned, bytes_read, truncated_files


def score_intent_drift(
    repo_root: str | Path,
    *,
    intent_items: Sequence[Mapping[str, Any]] | None = None,
    code_paths: Sequence[str] | None = None,
    max_files: int = 200,
    max_bytes_per_file: int = 65536,
    stale_after_days: float = 30.0,
    now_epoch: float | None = None,
    emit_receipt: bool = False,
    expected_repo: str | None = None,
    git_ref: str = "origin/main",
    verify_git: bool = True,
) -> DriftReportV1:
    """Deterministically score intent-vs-code drift and surface stale goals.

    All disk reads are bounded by ``max_files`` and ``max_bytes_per_file``, and
    all returned strings are redacted for machine-local paths and secret tokens.
    """
    resolved_root = Path(repo_root).resolve()
    ref_epoch = float(now_epoch) if now_epoch is not None else time.time()

    if intent_items is None:
        raw_items: list[Mapping[str, Any]] = _load_mission_items(resolved_root)
    else:
        raw_items = [item for item in intent_items if isinstance(item, Mapping)]

    all_candidate_paths: list[str] = []
    if code_paths:
        all_candidate_paths.extend(str(p) for p in code_paths if str(p).strip())
    for item in raw_items:
        for key in ("paths", "target_paths", "files"):
            vals = item.get(key)
            if isinstance(vals, (list, tuple)):
                all_candidate_paths.extend(str(v) for v in vals if str(v).strip())

    corpus, files_scanned, bytes_read, truncated_files = _read_bounded_corpus(
        resolved_root,
        all_candidate_paths,
        max_files=max_files,
        max_bytes_per_file=max_bytes_per_file,
    )

    findings: list[DriftFindingV1] = []
    stale_goals: list[StaleGoalV1] = []
    aligned_count = 0
    drifted_count = 0

    for idx, item in enumerate(raw_items):
        goal_id = _redact_text(str(item.get("goal_id") or item.get("id") or f"goal-{idx + 1}"))
        statement = _redact_text(
            str(
                item.get("statement")
                or item.get("goal")
                or item.get("title")
                or item.get("summary")
                or ""
            )
        )
        raw_paths: list[str] = []
        for key in ("paths", "target_paths", "files"):
            vals = item.get(key)
            if isinstance(vals, (list, tuple)):
                raw_paths.extend(str(v) for v in vals if str(v).strip())
        ref_paths = tuple(dict.fromkeys(raw_paths))
        missing_paths = tuple(
            p for p in ref_paths if not (resolved_root / p).exists()
        )

        status_text = str(item.get("status") or "active").strip().lower()
        superseded_by = item.get("superseded_by")
        ts_epoch = _parse_iso_epoch(
            item.get("updated_at") or item.get("created_at") or item.get("timestamp")
        )
        age_days = max(0.0, (ref_epoch - ts_epoch) / 86400.0) if ts_epoch is not None else None

        if status_text == "superseded" or superseded_by is not None:
            stale_goals.append(
                StaleGoalV1(
                    goal_id=goal_id,
                    statement=statement,
                    reason="superseded",
                    age_days=age_days,
                    missing_paths=missing_paths,
                    evidence=f"status={status_text},superseded_by={superseded_by}",
                )
            )
        if missing_paths:
            stale_goals.append(
                StaleGoalV1(
                    goal_id=goal_id,
                    statement=statement,
                    reason="missing_path",
                    age_days=age_days,
                    missing_paths=missing_paths,
                    evidence=f"missing {len(missing_paths)} of {len(ref_paths)} referenced paths",
                )
            )
        if age_days is not None and stale_after_days >= 0.0 and age_days > stale_after_days:
            stale_goals.append(
                StaleGoalV1(
                    goal_id=goal_id,
                    statement=statement,
                    reason="aged",
                    age_days=age_days,
                    missing_paths=missing_paths,
                    evidence=f"age_days={age_days:.1f} exceeds threshold={stale_after_days:.1f}",
                )
            )

        keywords = [
            w.lower()
            for w in _TOKEN_WORD_RE.findall(statement)
            if w.lower() not in _DEFAULT_STOPWORDS
        ]
        unique_keywords = list(dict.fromkeys(keywords))

        if ref_paths and len(missing_paths) == len(ref_paths):
            finding_status = "missing_target"
            score = 1.0
            evidence = f"all {len(ref_paths)} referenced paths are missing"
        elif ref_paths and missing_paths:
            finding_status = "drifted"
            score = len(missing_paths) / len(ref_paths)
            evidence = f"{len(missing_paths)}/{len(ref_paths)} referenced paths missing"
        elif unique_keywords and corpus:
            matched = sum(1 for kw in unique_keywords if kw in corpus)
            ratio = matched / len(unique_keywords)
            score = max(0.0, min(1.0, 1.0 - ratio))
            finding_status = "aligned" if ratio >= 0.5 else "drifted"
            evidence = f"keyword_match={matched}/{len(unique_keywords)}"
        elif ref_paths:
            finding_status = "aligned"
            score = 0.0
            evidence = f"all {len(ref_paths)} referenced paths exist"
        else:
            finding_status = "aligned" if status_text == "active" else "drifted"
            score = 0.0 if finding_status == "aligned" else 0.5
            evidence = f"status={status_text},no_code_evidence"

        if finding_status == "aligned":
            aligned_count += 1
        else:
            drifted_count += 1

        findings.append(
            DriftFindingV1(
                goal_id=goal_id,
                status=finding_status,
                score=score,
                referenced_paths=ref_paths,
                missing_paths=missing_paths,
                evidence=_redact_text(evidence),
            )
        )

    overall_score = (
        sum(f.score for f in findings) / len(findings) if findings else 0.0
    )
    receipt_dict: dict[str, Any] | None = None
    if emit_receipt:
        receipt_obj = emit_intent_drift_receipt(
            resolved_root,
            expected_repo=expected_repo,
            git_ref=git_ref,
            verify_git=verify_git,
        )
        receipt_dict = receipt_obj.to_dict()

    return DriftReportV1(
        ok=True,
        repo_root_label=resolved_root.name or "repo",
        overall_drift_score=overall_score,
        goals_evaluated=len(findings),
        aligned_count=aligned_count,
        drifted_count=drifted_count,
        stale_goals=tuple(stale_goals),
        findings=tuple(findings),
        files_scanned=files_scanned,
        bytes_read=bytes_read,
        truncated_files=truncated_files,
        drift_receipt=receipt_dict,
    )


__all__ = [
    "AUTO_TRIGGER_LOCK_REL_PATH",
    "DEFAULT_DEBOUNCE_SECONDS",
    "DriftFindingV1",
    "DriftReportV1",
    "IntentDriftReceiptV1",
    "RecoverIntentAutoTriggerReceiptV1",
    "StaleGoalV1",
    "emit_intent_drift_receipt",
    "evaluate_and_trigger_recover_intent",
    "maybe_trigger_recover_intent_on_session_start",
    "score_intent_drift",
]
