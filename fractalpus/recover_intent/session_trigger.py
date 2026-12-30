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
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.intent_archaeology.airgap import ensure_airgap_exclude
from fractalpus.intent_archaeology.harvesters import (
    detect_unmined_repo_intent,
    harvest_repo_prompts,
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
        )

    # Enforce Bucket-A read-only airlock fail-closed before writing lock or harvesting.
    ensure_airgap_exclude(
        resolved_root,
        probe_filename="auto_trigger_lock.json",
        create_dir=True,
    )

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


__all__ = [
    "AUTO_TRIGGER_LOCK_REL_PATH",
    "DEFAULT_DEBOUNCE_SECONDS",
    "RecoverIntentAutoTriggerReceiptV1",
    "evaluate_and_trigger_recover_intent",
    "maybe_trigger_recover_intent_on_session_start",
]
