"""Fail-closed Native Blood hook shim with live SHA-256 verification.

Pure Python 3.10+ stdlib only, zero PYTHONPATH required, python -B / -I safe,
LF line endings, zero hardcoded usernames or machine-local paths.

CLI:
  python ./hooks/native_hook_shim.py <pre-tool-use|post-tool-use|pre-invocation|safety>
    [--native-bin PATH] [--sha256sums PATH] [--repo-root PATH]
    [--breaker-path PATH] [--ledger-path PATH] [--hooks-json PATH]
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import importlib.util
import ipaddress
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import types
from typing import Any
import uuid

_HOOKS_DIR = Path(__file__).resolve().parent
_MODULE_CACHE: dict[str, Any] = {}
_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

_VALID_PHASES: tuple[str, ...] = (
    "pre-tool-use",
    "post-tool-use",
    "pre-invocation",
    "safety",
)

_PHASE_TO_PY_SCRIPT: dict[str, str] = {
    "pre-tool-use": "pre_tool_use_dispatcher.py",
    "post-tool-use": "post_tool_use_dispatcher.py",
    "pre-invocation": "pre_invocation_dispatcher.py",
    "safety": "guard_universal_safety.py",
}

_TRUTHY_ENV: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_NATIVE_TIMEOUT_S = 4.5
_DAEMON_CONNECT_TIMEOUT_S = 0.015
_DAEMON_READ_TIMEOUT_S = 1.0
_DAEMON_MAX_FRAME_BYTES = 16 * 1024 * 1024
_DEFAULT_COOLDOWN_SECONDS = 300
_MAX_CONSECUTIVE_FAILURES = 3
_PYTHON_BASELINE_MS = 120.0
_CAPABILITY_ID = "native_blood.hooks"
_TARGET_NAME = "hooks"
_PROVENANCE_LIVE = "live_execution"
_MANIFEST_FILENAME = "fractalpus-native-SHA256SUMS.txt"
_ALT_MANIFEST_FILENAME = "SHA256SUMS.txt"

_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+[* ]?(.+?)\s*$")
_VERSION_PART_RE = re.compile(r"\d+")
_SHIM_CMD_RE = re.compile(
    r"(?P<prefix>.*?)(?P<shim>[^\s'\"]*native_hook_shim\.py['\"]?)\s+"
    r"(?P<phase>pre-tool-use|post-tool-use|pre-invocation|safety)"
    r"(?P<rest>.*)$",
    re.IGNORECASE,
)
_VALID_BREAKER_STATES: frozenset[str] = frozenset({"CLOSED", "OPEN", "HALF_OPEN"})
_NATIVE_DIRECT_CMD_RE = re.compile(
    r"^\s*(?:"
    r"(?:\"[^\"]*fractalpus-native(?:\.exe)?\"|'[^']*fractalpus-native(?:\.exe)?'|[^\s'\"]*fractalpus-native(?:\.exe)?)\s+hooks"
    r"|(?:\"[^\"]*fractalpus-hooks(?:\.exe)?\"|'[^']*fractalpus-hooks(?:\.exe)?'|[^\s'\"]*fractalpus-hooks(?:\.exe)?)"
    r")\s+(?P<phase>pre-tool-use|post-tool-use|pre-invocation|safety)(?:\s+.*)?$",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_timestamp(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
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
    return dt.astimezone(timezone.utc)


def _redact_single_line(text: str, max_len: int = 220) -> str:
    cleaned = " ".join(str(text).splitlines()).strip()
    if len(cleaned) > max_len:
        return cleaned[: max(0, max_len - 3)] + "..."
    return cleaned


def _log_stderr(detail: str) -> None:
    try:
        sys.stderr.write(f"[native_hook_shim] {_redact_single_line(detail)}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _emit_json_str(text: str) -> None:
    out = text.strip() + "\n"
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(out.encode("utf-8"))
        buf.flush()
    else:
        sys.stdout.write(out)
        sys.stdout.flush()


def _emit_json_obj(payload: dict[str, Any]) -> None:
    _emit_json_str(json.dumps(payload, ensure_ascii=False))


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = tf.name
            tf.write(data)
            tf.flush()
            try:
                os.fsync(tf.fileno())
            except OSError:
                pass
        os.replace(tmp_path, str(path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    encoded = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(path, encoded)


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"non-standard JSON constant: {token}")


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8-sig")
        obj = json.loads(raw, parse_constant=_reject_json_constant)
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _ensure_hooks_package() -> None:
    if "hooks" not in sys.modules:
        hooks_pkg = types.ModuleType("hooks")
        hooks_pkg.__path__ = [str(_HOOKS_DIR)]  # type: ignore[attr-defined]
        hooks_pkg.__package__ = "hooks"
        sys.modules["hooks"] = hooks_pkg


def _load_sibling_module(name: str) -> Any:
    """Load a sibling module from `hooks/` without mutating `sys.path`."""
    cached = _MODULE_CACHE.get(name)
    if cached is not None:
        return cached
    _ensure_hooks_package()
    module_path = _HOOKS_DIR / f"{name}.py"
    cache_key = f"hooks.{name}"
    existing = sys.modules.get(cache_key)
    if existing is not None and getattr(existing, "__file__", None):
        try:
            if Path(existing.__file__).resolve() == module_path.resolve():
                _MODULE_CACHE[name] = existing
                return existing
        except OSError:
            pass
    spec = importlib.util.spec_from_file_location(cache_key, str(module_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load sibling hook module {name!r} from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[cache_key] = module
    setattr(sys.modules["hooks"], name, module)
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(cache_key, None)
        raise
    _MODULE_CACHE[name] = module
    return module


def _detect_codex_or_claude_bytes(raw_bytes: bytes) -> bool:
    """Best-effort detection of Codex/Claude payloads for catastrophic fail-closed formatting."""
    if not raw_bytes:
        return False
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False
    try:
        obj = json.loads(text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError):
        low = text.lower()
        return any(
            marker in low
            for marker in (
                '"codex"',
                '"turn_id"',
                '"hook_event_name"',
                '"claude_code"',
                '"permission_mode"',
            )
        )
    if not isinstance(obj, dict):
        return False
    if "toolCall" in obj or "toolResult" in obj or "conversationId" in obj:
        return False
    for marker_key in ("harness", "client", "source"):
        val = obj.get(marker_key)
        if isinstance(val, str):
            low_val = val.strip().lower()
            if "codex" in low_val or "claude" in low_val:
                return True
    if any(
        k in obj
        for k in (
            "codex",
            "turn_id",
            "hook_event_name",
            "claude_code",
            "claude_code_version",
            "permission_mode",
        )
    ):
        return True
    if any(isinstance(k, str) and (k.startswith("codex_") or k.startswith("claude_")) for k in obj):
        return True
    return False


def _catastrophic_deny(reason: str, *, is_codex_or_claude: bool) -> dict[str, Any]:
    msg = f"[NATIVE-HOOK-SHIM] FAIL-CLOSED: {_redact_single_line(reason, max_len=240)}"
    resp: dict[str, Any] = {
        "decision": "deny",
        "reason": msg,
    }
    if is_codex_or_claude:
        resp["hookSpecificOutput"] = {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": msg,
        }
    return resp


def _is_deny_response(resp: Any) -> bool:
    if not isinstance(resp, dict):
        return False
    if str(resp.get("decision") or "").strip().lower() == "deny":
        return True
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        if str(hso.get("permissionDecision") or "").strip().lower() == "deny":
            return True
        if str(hso.get("decision") or "").strip().lower() == "deny":
            return True
    return False


def _is_valid_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _validate_breaker_target_entry(entry: dict[str, Any], *, require_target: bool = True) -> bool:
    if require_target:
        raw_target = entry.get("target")
        if not isinstance(raw_target, str) or not raw_target:
            return False
    elif "target" in entry:
        raw_target = entry.get("target")
        if not isinstance(raw_target, str) or not raw_target:
            return False

    raw_state = entry.get("state", "CLOSED")
    if not isinstance(raw_state, str) or raw_state not in _VALID_BREAKER_STATES:
        return False

    failure_count = entry.get("failure_count", 0)
    if isinstance(failure_count, bool) or not isinstance(failure_count, int) or failure_count < 0:
        return False

    for epoch_key in ("last_failure_epoch", "opened_at_epoch", "last_success_epoch"):
        val = entry.get(epoch_key)
        if val is not None and not _is_valid_finite_number(val):
            return False

    raw_reason = entry.get("last_failure_reason", "")
    if not isinstance(raw_reason, str):
        return False

    for bool_key in ("immediate_open", "probe_in_flight"):
        if not isinstance(entry.get(bool_key, False), bool):
            return False

    # Validate optional flat compatibility fields when present
    if "consecutive_failures" in entry and entry.get("consecutive_failures") is not None:
        cf = entry.get("consecutive_failures")
        if isinstance(cf, bool) or not isinstance(cf, int) or cf < 0:
            return False
    if "cooldown_seconds" in entry and entry.get("cooldown_seconds") is not None:
        cd = entry.get("cooldown_seconds")
        if not _is_valid_finite_number(cd) or float(cd) < 0.0:
            return False
    for ts_key in ("cooldown_until", "opened_at"):
        if ts_key in entry and entry.get(ts_key) is not None:
            if not isinstance(entry.get(ts_key), str) or _parse_iso_timestamp(entry.get(ts_key)) is None:
                return False
    return True


def _load_breaker_state(breaker_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Load and validate breaker state JSON.

    Returns (data, error_reason):
      - (None, None) when breaker file genuinely does not exist (CLOSED, allow native).
      - (None, "breaker_corrupt") when unreadable, non-file, empty, invalid JSON,
        non-finite constant, or invalid schema (FAIL CLOSED).
      - (dict, None) when valid.
    """
    try:
        exists = breaker_path.exists()
    except OSError:
        return None, "breaker_corrupt"
    if not exists:
        return None, None

    try:
        if not breaker_path.is_file():
            return None, "breaker_corrupt"
        raw = breaker_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None, "breaker_corrupt"

    if not raw.strip():
        return None, "breaker_corrupt"

    try:
        data = json.loads(raw, parse_constant=_reject_json_constant)
    except (ValueError, json.JSONDecodeError):
        return None, "breaker_corrupt"

    if not isinstance(data, dict):
        return None, "breaker_corrupt"

    if "corrupt_state_file" in data:
        corrupt_flag = data.get("corrupt_state_file")
        if not isinstance(corrupt_flag, bool) or corrupt_flag is True:
            return None, "breaker_corrupt"

    if "cooldown_seconds" in data and data.get("cooldown_seconds") is not None:
        cd = data.get("cooldown_seconds")
        if not _is_valid_finite_number(cd) or float(cd) < 0.0:
            return None, "breaker_corrupt"

    if "targets" in data:
        raw_targets = data.get("targets")
        if not isinstance(raw_targets, dict):
            return None, "breaker_corrupt"
        for key, value in raw_targets.items():
            if not isinstance(key, str) or not isinstance(value, dict):
                return None, "breaker_corrupt"
            if not _validate_breaker_target_entry(value, require_target=False):
                return None, "breaker_corrupt"

    if "state" in data or "consecutive_failures" in data or "cooldown_until" in data:
        if not _validate_breaker_target_entry(data, require_target=False):
            return None, "breaker_corrupt"

    return data, None


def _persist_breaker_probe_state(
    breaker_path: Path,
    existing: dict[str, Any],
    *,
    state: str,
    probe_in_flight: bool,
) -> None:
    """Atomically persist HALF_OPEN / probe_in_flight state preserving other targets."""
    prev_targets = existing.get("targets")
    new_targets = dict(prev_targets) if isinstance(prev_targets, dict) else {}
    prev_hooks = (
        dict(new_targets[_TARGET_NAME])
        if isinstance(new_targets.get(_TARGET_NAME), dict)
        else {}
    )
    prev_hooks.setdefault("target", _TARGET_NAME)
    prev_hooks["state"] = state
    prev_hooks["probe_in_flight"] = bool(probe_in_flight)
    new_targets[_TARGET_NAME] = prev_hooks

    updated = dict(existing)
    updated["schema_version"] = str(existing.get("schema_version") or "1.0")
    updated["corrupt_state_file"] = False
    updated["targets"] = new_targets
    if "state" in existing:
        updated["state"] = state
    if "probe_in_flight" in existing:
        updated["probe_in_flight"] = bool(probe_in_flight)
    _atomic_write_json(breaker_path, updated)


_BREAKER_LOCK_TIMEOUT_S = 2.0
_BREAKER_LOCK_STALE_S = 15.0


def _acquire_breaker_lock(
    breaker_path: Path,
    *,
    timeout_s: float = _BREAKER_LOCK_TIMEOUT_S,
    stale_s: float = _BREAKER_LOCK_STALE_S,
) -> Path | None:
    lock_path = Path(f"{breaker_path}.lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    deadline = time.monotonic() + timeout_s
    token = f"{os.getpid()}:{time.time():.6f}\n".encode("utf-8")
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except (FileExistsError, PermissionError):
            try:
                st = lock_path.stat()
                if (time.time() - st.st_mtime) > stale_s:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                return None
            time.sleep(random.uniform(0.002, 0.010))
        except OSError:
            return None
        else:
            try:
                os.write(fd, token)
            finally:
                os.close(fd)
            return lock_path


def _release_breaker_lock(lock_path: Path | None) -> None:
    if lock_path is None:
        return
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def _acquire_breaker_slot(breaker_path: Path) -> tuple[bool, str | None, bool, str | None]:
    """Check breaker state and atomically acquire a HALF_OPEN probe slot if due.

    Returns (allow_native, fallback_reason, acquired_probe, previous_state).
    """
    lock_path = _acquire_breaker_lock(breaker_path)
    if lock_path is None:
        return False, "breaker_lock_timeout", False, None
    try:
        data, err = _load_breaker_state(breaker_path)
        if err is not None:
            return False, err, False, None
        if data is None:
            return True, None, False, "CLOSED"

        now = datetime.now(timezone.utc)
        now_epoch = now.timestamp()
        raw_default_cd = data.get("cooldown_seconds", _DEFAULT_COOLDOWN_SECONDS)
        default_cooldown = (
            float(raw_default_cd)
            if _is_valid_finite_number(raw_default_cd) and float(raw_default_cd) >= 0.0
            else float(_DEFAULT_COOLDOWN_SECONDS)
        )

        targets = data.get("targets")
        hooks_entry = targets.get(_TARGET_NAME) if isinstance(targets, dict) else None
        entry = hooks_entry if isinstance(hooks_entry, dict) else data

        state = str(entry.get("state") or "CLOSED")
        probe_in_flight = bool(entry.get("probe_in_flight", False))

        if state == "CLOSED":
            return True, None, False, "CLOSED"

        if state == "HALF_OPEN":
            if probe_in_flight:
                return False, "half_open_probe_in_flight", False, "HALF_OPEN"
            try:
                _persist_breaker_probe_state(
                    breaker_path,
                    data,
                    state="HALF_OPEN",
                    probe_in_flight=True,
                )
            except OSError as exc:
                _log_stderr(f"breaker probe persist failed: {type(exc).__name__}: {exc}")
                return False, "breaker_write_error", False, "HALF_OPEN"
            return True, None, True, "HALF_OPEN"

        if state == "OPEN":
            if probe_in_flight:
                return False, "circuit_open", False, "OPEN"
            expired = False
            cooldown_until = _parse_iso_timestamp(entry.get("cooldown_until"))
            if cooldown_until is not None:
                expired = now >= cooldown_until
            else:
                opened_at_epoch = entry.get("opened_at_epoch")
                if _is_valid_finite_number(opened_at_epoch):
                    entry_cd = entry.get("cooldown_seconds", default_cooldown)
                    if _is_valid_finite_number(entry_cd) and float(entry_cd) >= 0.0:
                        expired = now_epoch >= (float(opened_at_epoch) + float(entry_cd))
            if not expired:
                return False, "circuit_open", False, "OPEN"
            try:
                _persist_breaker_probe_state(
                    breaker_path,
                    data,
                    state="HALF_OPEN",
                    probe_in_flight=True,
                )
            except OSError as exc:
                _log_stderr(f"breaker half-open persist failed: {type(exc).__name__}: {exc}")
                return False, "breaker_write_error", False, "OPEN"
            return True, None, True, "OPEN"

        return False, "breaker_corrupt", False, None
    finally:
        _release_breaker_lock(lock_path)


def _record_breaker_success(breaker_path: Path) -> None:
    lock_path = _acquire_breaker_lock(breaker_path)
    if lock_path is None:
        _log_stderr("breaker success record skipped: lock timeout")
        return
    try:
        existing, err = _load_breaker_state(breaker_path)
        if err is not None or existing is None:
            existing = {}
        now_epoch = datetime.now(timezone.utc).timestamp()
        prev_targets = existing.get("targets")
        new_targets = dict(prev_targets) if isinstance(prev_targets, dict) else {}
        prev_hooks = (
            new_targets.get(_TARGET_NAME)
            if isinstance(new_targets.get(_TARGET_NAME), dict)
            else {}
        )
        raw_last_failure_epoch = prev_hooks.get("last_failure_epoch")
        last_failure_epoch = (
            float(raw_last_failure_epoch)
            if _is_valid_finite_number(raw_last_failure_epoch)
            else None
        )
        raw_last_failure_reason = prev_hooks.get("last_failure_reason", "")
        last_failure_reason = (
            raw_last_failure_reason if isinstance(raw_last_failure_reason, str) else ""
        )

        hooks_state: dict[str, Any] = {
            "target": _TARGET_NAME,
            "state": "CLOSED",
            "failure_count": 0,
            "last_failure_epoch": last_failure_epoch,
            "last_failure_reason": last_failure_reason,
            "opened_at_epoch": None,
            "last_success_epoch": now_epoch,
            "immediate_open": False,
            "probe_in_flight": False,
            # Flat compatibility fields
            "consecutive_failures": 0,
            "opened_at": None,
            "cooldown_until": None,
        }
        new_targets[_TARGET_NAME] = hooks_state

        updated = dict(existing)
        updated["schema_version"] = "1.0"
        updated["failure_threshold"] = _MAX_CONSECUTIVE_FAILURES
        updated["cooldown_seconds"] = float(
            existing.get("cooldown_seconds", _DEFAULT_COOLDOWN_SECONDS)
            if _is_valid_finite_number(existing.get("cooldown_seconds"))
            else _DEFAULT_COOLDOWN_SECONDS
        )
        updated["corrupt_state_file"] = False
        updated["targets"] = new_targets
        updated.update(
            {
                "state": "CLOSED",
                "consecutive_failures": 0,
                "opened_at": None,
                "cooldown_until": None,
            }
        )
        _atomic_write_json(breaker_path, updated)
    except Exception as exc:
        _log_stderr(f"breaker success record failed: {type(exc).__name__}: {exc}")
    finally:
        _release_breaker_lock(lock_path)


def _trip_breaker_open_unlocked(
    breaker_path: Path,
    *,
    reason: str,
    consecutive_failures: int = _MAX_CONSECUTIVE_FAILURES,
    cooldown_seconds: int = _DEFAULT_COOLDOWN_SECONDS,
    immediate_open: bool = True,
) -> None:
    try:
        existing = _read_json_dict(breaker_path) or {}
        now = datetime.now(timezone.utc)
        now_epoch = now.timestamp()
        opened_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        cooldown_until = (now + timedelta(seconds=cooldown_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
        failures_int = max(0, int(consecutive_failures))
        reason_str = str(reason)

        prev_targets = existing.get("targets")
        prev_hooks = (
            prev_targets.get(_TARGET_NAME)
            if isinstance(prev_targets, dict) and isinstance(prev_targets.get(_TARGET_NAME), dict)
            else {}
        )
        raw_last_success = prev_hooks.get("last_success_epoch")
        last_success_epoch = (
            float(raw_last_success)
            if isinstance(raw_last_success, (int, float)) and not isinstance(raw_last_success, bool)
            else None
        )

        hooks_state: dict[str, Any] = {
            "target": _TARGET_NAME,
            "state": "OPEN",
            "failure_count": failures_int,
            "last_failure_epoch": now_epoch,
            "last_failure_reason": reason_str,
            "opened_at_epoch": now_epoch,
            "last_success_epoch": last_success_epoch,
            "immediate_open": bool(immediate_open),
            "probe_in_flight": False,
            # Flat compatibility fields
            "reason": reason_str,
            "consecutive_failures": failures_int,
            "opened_at": opened_at,
            "cooldown_seconds": float(cooldown_seconds),
            "cooldown_until": cooldown_until,
        }

        updated = dict(existing)
        updated["schema_version"] = "1.0"
        updated["failure_threshold"] = _MAX_CONSECUTIVE_FAILURES
        updated["cooldown_seconds"] = float(cooldown_seconds)
        updated["corrupt_state_file"] = False
        updated.update(
            {
                "state": "OPEN",
                "reason": reason_str,
                "consecutive_failures": failures_int,
                "opened_at": opened_at,
                "cooldown_until": cooldown_until,
            }
        )
        new_targets = dict(prev_targets) if isinstance(prev_targets, dict) else {}
        new_targets[_TARGET_NAME] = hooks_state
        updated["targets"] = new_targets
        _atomic_write_json(breaker_path, updated)
    except Exception as exc:
        _log_stderr(f"breaker write failed: {type(exc).__name__}: {exc}")


def _trip_breaker_open(
    breaker_path: Path,
    *,
    reason: str,
    consecutive_failures: int = _MAX_CONSECUTIVE_FAILURES,
    cooldown_seconds: int = _DEFAULT_COOLDOWN_SECONDS,
    immediate_open: bool = True,
) -> None:
    lock_path = _acquire_breaker_lock(breaker_path)
    if lock_path is None:
        _log_stderr("breaker trip skipped: lock timeout")
        return
    try:
        _trip_breaker_open_unlocked(
            breaker_path,
            reason=reason,
            consecutive_failures=consecutive_failures,
            cooldown_seconds=cooldown_seconds,
            immediate_open=immediate_open,
        )
    finally:
        _release_breaker_lock(lock_path)


def _record_breaker_failure(breaker_path: Path, *, reason: str) -> None:
    lock_path = _acquire_breaker_lock(breaker_path)
    if lock_path is None:
        _log_stderr("breaker failure record skipped: lock timeout")
        return
    try:
        existing = _read_json_dict(breaker_path) or {}
        targets = existing.get("targets")
        hooks_existing = targets.get(_TARGET_NAME) if isinstance(targets, dict) else None
        base_entry = hooks_existing if isinstance(hooks_existing, dict) else existing
        previous_state = str(base_entry.get("state") or "CLOSED")
        raw_prev = base_entry.get("failure_count")
        if raw_prev is None:
            raw_prev = base_entry.get("consecutive_failures")
        try:
            prev_failures = int(raw_prev or 0)
        except (TypeError, ValueError):
            prev_failures = 0
        failures = prev_failures + 1

        if previous_state == "HALF_OPEN" or failures >= _MAX_CONSECUTIVE_FAILURES:
            _trip_breaker_open_unlocked(
                breaker_path,
                reason=reason,
                consecutive_failures=failures,
                cooldown_seconds=_DEFAULT_COOLDOWN_SECONDS,
                immediate_open=False,
            )
            return

        now = datetime.now(timezone.utc)
        now_epoch = now.timestamp()
        now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        reason_str = str(reason)
        raw_last_success = base_entry.get("last_success_epoch")
        last_success_epoch = (
            float(raw_last_success)
            if isinstance(raw_last_success, (int, float)) and not isinstance(raw_last_success, bool)
            else None
        )

        hooks_state: dict[str, Any] = {
            "target": _TARGET_NAME,
            "state": "CLOSED",
            "failure_count": failures,
            "last_failure_epoch": now_epoch,
            "last_failure_reason": reason_str,
            "opened_at_epoch": None,
            "last_success_epoch": last_success_epoch,
            "immediate_open": False,
            "probe_in_flight": False,
            # Flat compatibility fields
            "reason": reason_str,
            "consecutive_failures": failures,
            "last_failure_at": now_iso,
        }
        updated = dict(existing)
        updated["schema_version"] = "1.0"
        updated["failure_threshold"] = _MAX_CONSECUTIVE_FAILURES
        updated["cooldown_seconds"] = float(_DEFAULT_COOLDOWN_SECONDS)
        updated["corrupt_state_file"] = False
        updated.update(
            {
                "state": "CLOSED",
                "reason": reason_str,
                "consecutive_failures": failures,
                "last_failure_at": now_iso,
            }
        )
        new_targets = dict(targets) if isinstance(targets, dict) else {}
        new_targets[_TARGET_NAME] = hooks_state
        updated["targets"] = new_targets
        _atomic_write_json(breaker_path, updated)
    except Exception as exc:
        _log_stderr(f"breaker failure record failed: {type(exc).__name__}: {exc}")
    finally:
        _release_breaker_lock(lock_path)


def _append_ledger_events(
    ledger_path: Path,
    *,
    phase: str,
    outcome_stage: str,
    details: dict[str, Any] | None = None,
    provenance: str | dict[str, Any] = _PROVENANCE_LIVE,
) -> None:
    """Append `invoked` + outcome records with canonical string provenance."""
    try:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        exec_id = f"exec_{uuid.uuid4().hex[:16]}"
        invoked_id = f"evt_{uuid.uuid4().hex[:16]}"
        outcome_id = f"evt_{uuid.uuid4().hex[:16]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        used_native = outcome_stage == "effective"
        prov_str = (
            provenance.strip()
            if isinstance(provenance, str) and provenance.strip()
            else _PROVENANCE_LIVE
        )
        invoked_detail = {"target": _TARGET_NAME, "phase": phase, "used_native": used_native}
        outcome_detail: dict[str, Any] = dict(invoked_detail)
        if isinstance(provenance, dict):
            outcome_detail.update(provenance)
        if details:
            outcome_detail.update(details)
        outcome_detail["used_native"] = used_native

        def _rec(event_id: str, parent_id: str | None, stage: str, det: dict[str, Any]) -> dict[str, Any]:
            return {
                "schema_version": "1.0",
                "event_id": event_id,
                "execution_id": exec_id,
                "parent_event_id": parent_id,
                "capability_id": _CAPABILITY_ID,
                "kind": "native_blood",
                "stage": stage,
                "state": stage,
                "used_native": used_native,
                "provenance": prov_str,
                "detail": dict(det),
                "details": dict(det),
                "metadata": dict(det),
                "timestamp": now_iso,
                "timestamp_utc": now_iso,
            }

        invoked_rec = _rec(invoked_id, None, "invoked", invoked_detail)
        outcome_rec = _rec(outcome_id, invoked_id, outcome_stage, outcome_detail)
        blob = (
            json.dumps(invoked_rec, sort_keys=True) + "\n" + json.dumps(outcome_rec, sort_keys=True) + "\n"
        ).encode("utf-8")
        with open(ledger_path, "ab") as fh:
            fh.write(blob)
            fh.flush()
    except Exception as exc:
        _log_stderr(f"ledger append skipped: {type(exc).__name__}: {exc}")


def _version_sort_key(name: str) -> tuple[int, tuple[int, ...], str]:
    cleaned = name.strip().lstrip("vV")
    nums = tuple(int(part) for part in _VERSION_PART_RE.findall(cleaned))
    if nums:
        return (1, nums, name)
    return (0, (), name)


def _binary_candidates() -> tuple[str, ...]:
    if os.name == "nt":
        return (
            "fractalpus-native.exe",
            "fractalpus-native",
            "fractalpus-hooks.exe",
            "fractalpus-hooks",
        )
    return (
        "fractalpus-native",
        "fractalpus-native.exe",
        "fractalpus-hooks",
        "fractalpus-hooks.exe",
    )


def _find_binary_in_dir(base_dir: Path, names: tuple[str, ...]) -> Path | None:
    if not base_dir.is_dir():
        return None
    version_dirs: list[tuple[tuple[int, tuple[int, ...], str], Path]] = []
    try:
        for entry in base_dir.iterdir():
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            for bin_name in names:
                cand = entry / bin_name
                if cand.is_file():
                    version_dirs.append((_version_sort_key(entry.name), cand))
                    break
    except OSError:
        return None
    if version_dirs:
        version_dirs.sort(key=lambda item: item[0], reverse=True)
        return version_dirs[0][1]
    return next((base_dir / n for n in names if (base_dir / n).is_file()), None)


def _resolve_native_binary(cli_native_bin: str | None, *, repo_root: Path | None = None) -> Path | None:
    if cli_native_bin is not None:
        cleaned = cli_native_bin.strip()
        cand = Path(cleaned).expanduser() if cleaned else None
        return cand if cand is not None and cand.is_file() else None
    env_bin = os.environ.get("FRACTALPUS_NATIVE_HOOKS_BIN", "").strip()
    if env_bin:
        cand = Path(env_bin).expanduser()
        return cand if cand.is_file() else None
    names = _binary_candidates()
    env_dir = os.environ.get("FRACTALPUS_NATIVE_BIN_DIR", "").strip()
    if env_dir:
        return _find_binary_in_dir(Path(env_dir).expanduser(), names)
    plugin_root = _HOOKS_DIR.parent
    search_dirs = [Path.home() / ".config" / "fractalpus" / "bin"]
    if repo_root is not None:
        search_dirs.extend((repo_root / ".ops" / "native_bin", repo_root / ".ops" / "native"))
    search_dirs.extend((plugin_root / ".ops" / "native_bin", plugin_root / ".ops" / "native", plugin_root / "bin"))
    for base_dir in dict.fromkeys(search_dirs):
        hit = _find_binary_in_dir(base_dir, names)
        if hit is not None:
            return hit
    for bin_name in names:
        which_hit = shutil.which(bin_name)
        if which_hit and Path(which_hit).is_file():
            return Path(which_hit).resolve()
    return None


def _parse_sha256sums(manifest_path: Path) -> tuple[dict[str, str] | None, str | None]:
    """Parse a standard SHA256SUMS file, rejecting traversal and conflicting duplicates."""
    try:
        if not manifest_path.is_file():
            return None, "manifest_missing"
        text = manifest_path.read_text(encoding="utf-8-sig")
    except OSError:
        return None, "manifest_unreadable"

    entries: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE_RE.match(line)
        if not match:
            return None, "manifest_malformed"
        digest = match.group(1).lower()
        filename = match.group(2).strip()
        if (
            not filename
            or ".." in filename
            or "/" in filename
            or "\\" in filename
            or Path(filename).name != filename
        ):
            return None, "manifest_path_traversal"
        existing = entries.get(filename)
        if existing is not None and not hmac.compare_digest(existing, digest):
            return None, "manifest_conflicting_duplicate"
        entries[filename] = digest
    return entries, None


def _compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _verify_native_binary_sha256(
    native_bin: Path,
    cli_sha256sums: str | None,
) -> tuple[bool, str | None, str | None]:
    """Return (ok, actual_sha256, failure_detail)."""
    if cli_sha256sums and cli_sha256sums.strip():
        manifest_path = Path(cli_sha256sums.strip()).expanduser()
    else:
        primary_manifest = native_bin.parent / _MANIFEST_FILENAME
        alt_manifest = native_bin.parent / _ALT_MANIFEST_FILENAME
        manifest_path = (
            primary_manifest
            if primary_manifest.is_file() or not alt_manifest.is_file()
            else alt_manifest
        )
    entries, parse_err = _parse_sha256sums(manifest_path)
    if entries is None:
        return False, None, parse_err or "manifest_invalid"

    expected = entries.get(native_bin.name)
    if expected is None and os.name == "nt":
        target_low = native_bin.name.lower()
        matches = [v for k, v in entries.items() if k.lower() == target_low]
        if len(matches) == 1:
            expected = matches[0]
    if expected is None:
        return False, None, "manifest_entry_missing"

    try:
        actual = _compute_file_sha256(native_bin)
    except OSError:
        return False, None, "binary_unreadable"

    if not hmac.compare_digest(actual, expected):
        return False, actual, "sha256_mismatch"
    return True, actual, None


def _rewrite_shim_command_str(cmd: str) -> str:
    if "fractalpus-session-mission" in cmd:
        return cmd
    if "native_hook_shim.py" in cmd:
        match = _SHIM_CMD_RE.match(cmd.strip())
        if not match:
            return cmd
        prefix = match.group("prefix")
        shim_token = match.group("shim")
        phase = match.group("phase").lower()
        py_script = _PHASE_TO_PY_SCRIPT.get(phase)
        if not py_script:
            return cmd
        replacement = shim_token.replace("native_hook_shim.py", py_script)
        return f"{prefix}{replacement}".rstrip()
    low_cmd = cmd.lower()
    if "fractalpus-hooks" in low_cmd or "fractalpus-native" in low_cmd:
        match = _NATIVE_DIRECT_CMD_RE.match(cmd.strip())
        if not match:
            return cmd
        phase = match.group("phase").lower()
        py_script = _PHASE_TO_PY_SCRIPT.get(phase)
        if not py_script:
            return cmd
        return f"python ./hooks/{py_script}"
    return cmd


def _revert_hooks_obj(obj: Any) -> tuple[Any, bool]:
    if isinstance(obj, dict):
        changed = False
        new_dict: dict[str, Any] = {}
        for key, val in obj.items():
            if key == "command" and isinstance(val, str):
                rewritten = _rewrite_shim_command_str(val)
                if rewritten != val:
                    changed = True
                new_dict[key] = rewritten
            elif key == "args" and isinstance(val, list):
                joined = " ".join(str(x) for x in val)
                if "fractalpus-session-mission" not in joined and "native_hook_shim.py" in joined:
                    new_args = list(val)
                    replaced = False
                    for idx, item in enumerate(new_args):
                        if isinstance(item, str) and "native_hook_shim.py" in item:
                            phase_idx = idx + 1
                            if phase_idx < len(new_args):
                                phase = str(new_args[phase_idx]).strip().lower()
                                py_script = _PHASE_TO_PY_SCRIPT.get(phase)
                                if py_script:
                                    new_args[idx] = item.replace(
                                        "native_hook_shim.py", py_script
                                    )
                                    # Drop shim phase and any shim-only flags after it.
                                    new_args = new_args[: idx + 1]
                                    changed = True
                                    replaced = True
                                    break
                    new_dict[key] = new_args if replaced else val
                elif "fractalpus-session-mission" not in joined and "fractalpus-native" in joined.lower():
                    new_args = list(val)
                    replaced = False
                    for idx, item in enumerate(new_args):
                        if isinstance(item, str) and "fractalpus-native" in item.lower():
                            if idx + 2 < len(new_args) and str(new_args[idx + 1]).strip().lower() == "hooks":
                                phase = str(new_args[idx + 2]).strip().lower()
                                py_script = _PHASE_TO_PY_SCRIPT.get(phase)
                                if py_script:
                                    new_args = new_args[:idx] + [f"./hooks/{py_script}"]
                                    changed = True
                                    replaced = True
                                    break
                    new_dict[key] = new_args if replaced else val
                elif "fractalpus-session-mission" not in joined and "fractalpus-hooks" in joined.lower():
                    new_args = list(val)
                    replaced = False
                    for idx, item in enumerate(new_args):
                        if isinstance(item, str) and "fractalpus-hooks" in item.lower():
                            phase_idx = idx + 1
                            if phase_idx < len(new_args):
                                phase = str(new_args[phase_idx]).strip().lower()
                                py_script = _PHASE_TO_PY_SCRIPT.get(phase)
                                if py_script:
                                    new_args = new_args[:idx] + [f"./hooks/{py_script}"]
                                    changed = True
                                    replaced = True
                                    break
                    new_dict[key] = new_args if replaced else val
                else:
                    new_dict[key] = val
            else:
                new_val, sub_changed = _revert_hooks_obj(val)
                if sub_changed:
                    changed = True
                new_dict[key] = new_val
        return new_dict, changed
    if isinstance(obj, list):
        changed = False
        new_list: list[Any] = []
        for item in obj:
            if isinstance(item, str):
                rewritten = _rewrite_shim_command_str(item)
                if rewritten != item:
                    changed = True
                new_list.append(rewritten)
            else:
                new_item, sub_changed = _revert_hooks_obj(item)
                if sub_changed:
                    changed = True
                new_list.append(new_item)
        return new_list, changed
    return obj, False


def _auto_revert_hooks_json(hooks_json_path: Path | None) -> bool:
    """Atomically revert shim entries in hooks.json to python_fallback dispatchers."""
    if hooks_json_path is None:
        return False
    try:
        if not hooks_json_path.is_file():
            return False
        data = _read_json_dict(hooks_json_path)
        if data is None:
            return False
        reverted, changed = _revert_hooks_obj(data)
        if changed and isinstance(reverted, dict):
            _atomic_write_json(hooks_json_path, reverted)
            return True
    except Exception as exc:
        _log_stderr(f"hooks.json auto-revert failed: {type(exc).__name__}: {exc}")
    return False


def _build_native_cmd(native_bin: Path, phase: str) -> list[str]:
    if native_bin.name.lower().startswith("fractalpus-native"):
        return [str(native_bin), "hooks", phase]
    return [str(native_bin), phase]


def _run_python_fallback(phase: str, raw_stdin_bytes: bytes) -> dict[str, Any]:
    """Execute the matching Python dispatcher in-process with zero sys.path mutation."""
    is_codex_or_claude = _detect_codex_or_claude_bytes(raw_stdin_bytes)
    env = _load_sibling_module("_hook_envelope")
    try:
        text = raw_stdin_bytes.decode("utf-8").lstrip("\ufeff").strip()
    except UnicodeDecodeError as exc:
        if phase in ("pre-tool-use", "safety"):
            harness = env.Harness.CODEX if is_codex_or_claude else env.Harness.ANTIGRAVITY
            return env.format_hook_response(
                decision="deny",
                reason=(
                    f"[NATIVE-HOOK-SHIM] FAIL-CLOSED: invalid UTF-8 on stdin "
                    f"({type(exc).__name__})."
                ),
                harness=harness,
                event_type=env.EventType.PRE_TOOL_USE,
            )
        return {}
    if not text:
        return {}

    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        if phase in ("pre-tool-use", "safety"):
            harness = env.Harness.CODEX if is_codex_or_claude else env.Harness.ANTIGRAVITY
            return env.format_hook_response(
                decision="deny",
                reason=(
                    f"[NATIVE-HOOK-SHIM] FAIL-CLOSED: malformed JSON on stdin "
                    f"({type(exc).__name__})."
                ),
                harness=harness,
                event_type=env.EventType.PRE_TOOL_USE,
            )
        return {}

    if not isinstance(parsed, dict):
        if phase in ("pre-tool-use", "safety"):
            harness = env.Harness.CODEX if is_codex_or_claude else env.Harness.ANTIGRAVITY
            return env.format_hook_response(
                decision="deny",
                reason=(
                    f"[NATIVE-HOOK-SHIM] FAIL-CLOSED: expected JSON object, "
                    f"got {type(parsed).__name__}."
                ),
                harness=harness,
                event_type=env.EventType.PRE_TOOL_USE,
            )
        return {}

    if not parsed:
        return {}

    if phase == "pre-tool-use":
        mod = _load_sibling_module("pre_tool_use_dispatcher")
        res = mod.dispatch_pre_tool_use(parsed, allow_native=False)
        return res if isinstance(res, dict) else {}

    if phase == "post-tool-use":
        mod = _load_sibling_module("post_tool_use_dispatcher")
        res = mod.dispatch_post_tool_use(parsed)
        return res if isinstance(res, dict) else {}

    if phase == "pre-invocation":
        mod = _load_sibling_module("pre_invocation_dispatcher")
        res = mod.dispatch_pre_invocation(parsed)
        return res if isinstance(res, dict) else {}

    if phase == "safety":
        safety_mod = _load_sibling_module("guard_universal_safety")
        event = env.parse_hook_event(parsed, default_event=env.EventType.PRE_TOOL_USE)
        res = safety_mod._evaluate_hook_event(event)
        return env.format_hook_response(
            decision=str(res.get("decision") or "allow") if isinstance(res, dict) else "deny",
            reason=str(res.get("reason") or "") if isinstance(res, dict) else "invalid safety result",
            harness=event.harness,
            event_type=env.EventType.PRE_TOOL_USE,
        )

    raise ValueError(f"Unsupported hook phase: {phase!r}")


def _run_bucket_a_safety_check(
    phase: str,
    parsed_in: dict[str, Any],
    *,
    is_codex_or_claude: bool,
) -> dict[str, Any] | None:
    """Verify Bucket-A Python safety parity before forwarding any native ALLOW.

    Returns a fail-closed deny response dict if Python Bucket-A safety denies or
    errors, or ``None`` when Bucket-A safety permits the call.
    """
    if phase not in ("pre-tool-use", "safety"):
        return None
    try:
        env = _load_sibling_module("_hook_envelope")
        safety_mod = _load_sibling_module("guard_universal_safety")
        event = env.parse_hook_event(parsed_in, default_event=env.EventType.PRE_TOOL_USE)
        res = safety_mod._evaluate_hook_event(event)
        if not isinstance(res, dict):
            return env.format_hook_response(
                decision="deny",
                reason="[NATIVE-HOOK-SHIM] FAIL-CLOSED: invalid Bucket-A safety result.",
                harness=event.harness,
                event_type=env.EventType.PRE_TOOL_USE,
            )
        if str(res.get("decision") or "").strip().lower() == "deny":
            return env.format_hook_response(
                decision="deny",
                reason=str(res.get("reason") or "Blocked by universal safety guard."),
                harness=event.harness,
                event_type=env.EventType.PRE_TOOL_USE,
            )
        return None
    except Exception as exc:
        return _catastrophic_deny(
            f"Bucket-A safety check error ({type(exc).__name__}: {exc})",
            is_codex_or_claude=is_codex_or_claude,
        )


def _fallback_and_emit(
    phase: str,
    raw_stdin_bytes: bytes,
    *,
    ledger_path: Path,
    fallback_reason: str,
    is_codex_or_claude: bool,
    extra_details: dict[str, Any] | None = None,
    extra_provenance: dict[str, Any] | None = None,
) -> int:
    det: dict[str, Any] = {"fallback_reason": fallback_reason}
    if extra_provenance:
        det.update(extra_provenance)
    if extra_details:
        det.update(extra_details)
    _append_ledger_events(
        ledger_path,
        phase=phase,
        outcome_stage="degraded",
        details=det,
    )
    try:
        resp = _run_python_fallback(phase, raw_stdin_bytes)
        _emit_json_obj(resp)
    except Exception as exc:
        _log_stderr(f"python fallback failed: {type(exc).__name__}: {exc}")
        _emit_json_obj(
            _catastrophic_deny(
                f"python fallback error ({type(exc).__name__}: {exc})",
                is_codex_or_claude=is_codex_or_claude,
            )
        )
    return 0


def _is_loopback_host(host: Any) -> bool:
    if not isinstance(host, str):
        return False
    cleaned = host.strip().lower()
    if not cleaned:
        return False
    if cleaned == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return addr in (ipaddress.IPv4Address("127.0.0.1"), ipaddress.IPv6Address("::1"))


def _recv_exact(sock: socket.socket, size: int) -> bytes | None:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _try_hook_daemon_dispatch(
    state_path: Path,
    *,
    phase: str,
    stdin_text: str,
) -> tuple[dict[str, Any], str | None, str, dict[str, Any]] | None:
    """Attempt fast-path local IPC dispatch via the persistent hook daemon.

    Returns ``(response_dict, raw_stdout_or_none, outcome_stage, ledger_details)``
    on a valid ``ok: true`` response, or ``None`` to silently fall through to
    direct native binary verification and invocation.
    """
    state = _read_json_dict(state_path)
    if state is None:
        return None
    host = state.get("host")
    port = state.get("port")
    token = state.get("token")
    if not _is_loopback_host(host):
        return None
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        return None
    if not isinstance(token, str) or not token.strip():
        return None

    req_obj = {
        "token": token,
        "op": "dispatch",
        "phase": phase,
        "stdin_utf8": stdin_text,
    }
    try:
        req_bytes = json.dumps(req_obj, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError):
        return None
    if not req_bytes or len(req_bytes) > _DAEMON_MAX_FRAME_BYTES:
        return None

    t0 = time.perf_counter()
    try:
        with socket.create_connection((host.strip(), port), timeout=_DAEMON_CONNECT_TIMEOUT_S) as sock:
            sock.settimeout(_DAEMON_READ_TIMEOUT_S)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            sock.sendall(struct.pack("!I", len(req_bytes)) + req_bytes)
            header = _recv_exact(sock, 4)
            if header is None:
                return None
            (resp_len,) = struct.unpack("!I", header)
            if resp_len == 0 or resp_len > _DAEMON_MAX_FRAME_BYTES:
                return None
            body = _recv_exact(sock, resp_len)
            if body is None:
                return None
    except (OSError, struct.error, ValueError):
        return None
    daemon_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    try:
        data = json.loads(body.decode("utf-8", errors="strict"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("ok") is not True:
        return None

    response_dict: dict[str, Any] | None = None
    emit_text: str | None = None
    raw_resp = data.get("response")
    raw_stdout = data.get("stdout")
    if isinstance(raw_resp, dict):
        response_dict = raw_resp
    elif isinstance(raw_stdout, str) and raw_stdout.strip():
        try:
            parsed_stdout = json.loads(raw_stdout, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError):
            return None
        if isinstance(parsed_stdout, dict):
            response_dict = parsed_stdout
            emit_text = raw_stdout
    if response_dict is None:
        return None

    raw_mode = data.get("mode")
    daemon_mode = raw_mode if isinstance(raw_mode, str) and raw_mode.strip() else "unknown"
    used_native_sub = bool(data.get("used_native_subprocess", False))
    native_verified = bool(data.get("native_bin_verified", False))
    raw_native_ms = data.get("native_ms")
    native_ms = (
        round(float(raw_native_ms), 3)
        if _is_valid_finite_number(raw_native_ms) and float(raw_native_ms) >= 0.0
        else None
    )
    raw_sha = data.get("sha256")
    binary_sha256 = raw_sha if isinstance(raw_sha, str) and raw_sha.strip() else None
    raw_pid = data.get("pid")
    daemon_pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None

    ledger_details: dict[str, Any] = {
        "daemon_used": True,
        "daemon_mode": daemon_mode,
        "daemon_ms": daemon_ms,
        "used_native_subprocess": used_native_sub,
        "native_bin_verified": native_verified,
        "python_baseline_ms": _PYTHON_BASELINE_MS,
        "saved_ms": round(_PYTHON_BASELINE_MS - daemon_ms, 3),
    }
    if native_ms is not None:
        ledger_details["native_ms"] = native_ms
    if binary_sha256 is not None:
        ledger_details["binary_sha256"] = binary_sha256
    if daemon_pid is not None:
        ledger_details["daemon_pid"] = daemon_pid

    outcome_stage = "effective" if (used_native_sub or native_verified) else "degraded"
    return response_dict, emit_text, outcome_stage, ledger_details


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="native_hook_shim.py",
        description="Fail-closed Native Blood hook shim with SHA-256 verification.",
    )
    parser.add_argument("phase", nargs="?", default="pre-tool-use", choices=_VALID_PHASES)
    parser.add_argument("--native-bin", dest="native_bin", default=None)
    parser.add_argument("--expected-sha256", dest="expected_sha256", default=None)
    parser.add_argument("--sha256sums", dest="sha256sums", default=None)
    parser.add_argument("--repo-root", dest="repo_root", default=None)
    parser.add_argument("--breaker-path", dest="breaker_path", default=None)
    parser.add_argument("--ledger-path", dest="ledger_path", default=None)
    parser.add_argument("--hooks-json", dest="hooks_json", default=None)
    parser.add_argument("--daemon-state", dest="daemon_state", default=None)
    return parser.parse_args(argv)


def _read_stdin_bytes_once() -> bytes:
    stream = getattr(sys, "stdin", None)
    if stream is None:
        return b""
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        raw = buf.read()
    else:
        raw = stream.read().encode("utf-8")
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    return raw


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    phase: str = args.phase

    # 1. Read stdin bytes ONCE, strip UTF-8 BOM. Empty/whitespace -> {}\n exit 0.
    raw_stdin = _read_stdin_bytes_once()
    if not raw_stdin.strip():
        _emit_json_obj({})
        return 0

    # 2. Best-effort Codex/Claude detection for catastrophic fail-closed formatting.
    is_codex_or_claude = _detect_codex_or_claude_bytes(raw_stdin)

    # 3. Resolve paths.
    repo_root = (
        Path(args.repo_root).expanduser().resolve()
        if args.repo_root
        else Path(__file__).resolve().parent.parent
    )
    breaker_path = (
        Path(args.breaker_path).expanduser()
        if args.breaker_path
        else repo_root / ".ops" / "native_circuit_breaker.json"
    )
    ledger_path = (
        Path(args.ledger_path).expanduser()
        if args.ledger_path
        else repo_root / ".ops" / "capability_ledger.jsonl"
    )
    hooks_json_raw = (
        args.hooks_json
        if args.hooks_json is not None and str(args.hooks_json).strip()
        else os.environ.get("FRACTALPUS_HOOKS_JSON_AUTO_REVERT", "").strip()
    )
    hooks_json_path = Path(hooks_json_raw).expanduser() if hooks_json_raw else None

    try:
        # 3b. Strict UTF-8 and standard JSON validation before any native invocation.
        try:
            stdin_text = raw_stdin.decode("utf-8")
        except UnicodeDecodeError:
            return _fallback_and_emit(
                phase,
                raw_stdin,
                ledger_path=ledger_path,
                fallback_reason="invalid_stdin_utf8",
                is_codex_or_claude=is_codex_or_claude,
            )
        try:
            json.loads(stdin_text, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError):
            return _fallback_and_emit(
                phase,
                raw_stdin,
                ledger_path=ledger_path,
                fallback_reason="invalid_stdin_json",
                is_codex_or_claude=is_codex_or_claude,
            )

        # 3c. PostToolUse semantic parity: always delegate to Python JIT/WAL chain.
        if phase == "post-tool-use":
            return _fallback_and_emit(
                phase,
                raw_stdin,
                ledger_path=ledger_path,
                fallback_reason="post_tool_use_python_parity",
                is_codex_or_claude=is_codex_or_claude,
            )

        # 4. Opt-out env check.
        opt_out = os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower()
        if opt_out in _TRUTHY_ENV:
            return _fallback_and_emit(
                phase,
                raw_stdin,
                ledger_path=ledger_path,
                fallback_reason="opt_out_env",
                is_codex_or_claude=is_codex_or_claude,
            )

        # 4b. Optional fast-path local IPC hook daemon dispatch.
        daemon_opt_out = os.environ.get("FRACTALPUS_DISABLE_HOOK_DAEMON", "").strip().lower()
        if (
            daemon_opt_out not in _TRUTHY_ENV
            and args.native_bin is None
            and args.expected_sha256 is None
            and args.sha256sums is None
        ):
            daemon_state_raw = (
                args.daemon_state
                if args.daemon_state is not None and str(args.daemon_state).strip()
                else os.environ.get("FRACTALPUS_HOOK_DAEMON_STATE", "").strip()
            )
            daemon_state_path = (
                Path(daemon_state_raw).expanduser()
                if daemon_state_raw
                else repo_root / ".ops" / "native_hook_daemon.json"
            )
            daemon_hit = _try_hook_daemon_dispatch(
                daemon_state_path,
                phase=phase,
                stdin_text=stdin_text,
            )
            if daemon_hit is not None:
                resp_dict, emit_text, outcome_stage, daemon_details = daemon_hit
                if emit_text is not None:
                    _emit_json_str(emit_text)
                else:
                    _emit_json_obj(resp_dict)
                _append_ledger_events(
                    ledger_path,
                    phase=phase,
                    outcome_stage=outcome_stage,
                    details=daemon_details,
                )
                return 0

        # 5. Circuit breaker check (fail-closed + atomic HALF_OPEN probe acquire).
        allowed_native, breaker_deny_reason, acquired_probe, _prev_state = _acquire_breaker_slot(
            breaker_path
        )
        if not allowed_native:
            return _fallback_and_emit(
                phase,
                raw_stdin,
                ledger_path=ledger_path,
                fallback_reason=breaker_deny_reason or "circuit_open",
                is_codex_or_claude=is_codex_or_claude,
            )

        probe_completed = False
        try:
            # 5b. Validate explicit --expected-sha256 format before resolving/spawning binary.
            expected_sha256: str | None = args.expected_sha256
            if expected_sha256 is not None:
                if not isinstance(expected_sha256, str) or not _HEX_SHA256_RE.match(expected_sha256):
                    _trip_breaker_open(
                        breaker_path,
                        reason="expected_sha256_invalid",
                        immediate_open=True,
                    )
                    probe_completed = True
                    return _fallback_and_emit(
                        phase,
                        raw_stdin,
                        ledger_path=ledger_path,
                        fallback_reason="expected_sha256_invalid",
                        is_codex_or_claude=is_codex_or_claude,
                    )

            # 6. Resolve native binary.
            native_bin = _resolve_native_binary(args.native_bin, repo_root=repo_root)
            if native_bin is None or not native_bin.is_file():
                if expected_sha256 is not None:
                    _trip_breaker_open(
                        breaker_path,
                        reason="native_binary_missing",
                        immediate_open=True,
                    )
                    probe_completed = True
                    return _fallback_and_emit(
                        phase,
                        raw_stdin,
                        ledger_path=ledger_path,
                        fallback_reason="native_binary_missing",
                        is_codex_or_claude=is_codex_or_claude,
                    )
                if acquired_probe:
                    _trip_breaker_open(
                        breaker_path,
                        reason="binary_absent",
                        immediate_open=False,
                    )
                    probe_completed = True
                return _fallback_and_emit(
                    phase,
                    raw_stdin,
                    ledger_path=ledger_path,
                    fallback_reason="binary_absent",
                    is_codex_or_claude=is_codex_or_claude,
                )

            # 7. Live SHA-256 verification (hmac.compare_digest).
            actual_sha256: str | None = None
            if expected_sha256 is not None:
                try:
                    actual_sha256 = _compute_file_sha256(native_bin)
                except OSError:
                    _trip_breaker_open(
                        breaker_path,
                        reason="native_binary_unreadable",
                        immediate_open=True,
                    )
                    probe_completed = True
                    return _fallback_and_emit(
                        phase,
                        raw_stdin,
                        ledger_path=ledger_path,
                        fallback_reason="native_binary_unreadable",
                        is_codex_or_claude=is_codex_or_claude,
                    )
                if not hmac.compare_digest(actual_sha256, expected_sha256):
                    _trip_breaker_open(
                        breaker_path,
                        reason="sha256_mismatch",
                        immediate_open=True,
                    )
                    probe_completed = True
                    reverted = _auto_revert_hooks_json(hooks_json_path)
                    return _fallback_and_emit(
                        phase,
                        raw_stdin,
                        ledger_path=ledger_path,
                        fallback_reason="sha256_mismatch",
                        is_codex_or_claude=is_codex_or_claude,
                        extra_details={
                            "verify_detail": "sha256_mismatch",
                            "hooks_json_reverted": reverted,
                            "binary_sha256": actual_sha256,
                        },
                    )
                if args.sha256sums is not None and str(args.sha256sums).strip():
                    verified, manifest_sha256, verify_err = _verify_native_binary_sha256(
                        native_bin,
                        args.sha256sums,
                    )
                    if not verified or not manifest_sha256:
                        _trip_breaker_open(
                            breaker_path,
                            reason="sha256_mismatch",
                            immediate_open=True,
                        )
                        probe_completed = True
                        reverted = _auto_revert_hooks_json(hooks_json_path)
                        return _fallback_and_emit(
                            phase,
                            raw_stdin,
                            ledger_path=ledger_path,
                            fallback_reason="sha256_mismatch",
                            is_codex_or_claude=is_codex_or_claude,
                            extra_details={
                                "verify_detail": verify_err or "sha256_mismatch",
                                "hooks_json_reverted": reverted,
                                "binary_sha256": manifest_sha256 or actual_sha256,
                            },
                        )
            else:
                verified, actual_sha256, verify_err = _verify_native_binary_sha256(
                    native_bin,
                    args.sha256sums,
                )
                if not verified or not actual_sha256:
                    _trip_breaker_open(
                        breaker_path,
                        reason="sha256_tamper",
                        consecutive_failures=_MAX_CONSECUTIVE_FAILURES,
                        cooldown_seconds=_DEFAULT_COOLDOWN_SECONDS,
                        immediate_open=True,
                    )
                    probe_completed = True
                    reverted = _auto_revert_hooks_json(hooks_json_path)
                    return _fallback_and_emit(
                        phase,
                        raw_stdin,
                        ledger_path=ledger_path,
                        fallback_reason="sha256_tamper",
                        is_codex_or_claude=is_codex_or_claude,
                        extra_details={
                            "verify_detail": verify_err or "sha256_tamper",
                            "hooks_json_reverted": reverted,
                            "binary_sha256": actual_sha256,
                        },
                    )

            # Bucket-A fail-closed pre-check BEFORE spawning native binary so Python denies
            # NEVER bypass Bucket-A safety AND NEVER let native consume/discard urgent inbox files.
            if phase in ("pre-tool-use", "safety"):
                parsed_in = json.loads(stdin_text, parse_constant=_reject_json_constant)
                if isinstance(parsed_in, dict):
                    bucket_a_deny = _run_bucket_a_safety_check(
                        phase,
                        parsed_in,
                        is_codex_or_claude=is_codex_or_claude,
                    )
                    if isinstance(bucket_a_deny, dict) and _is_deny_response(bucket_a_deny):
                        probe_completed = True
                        if acquired_probe:
                            _record_breaker_success(breaker_path)
                        _emit_json_obj(bucket_a_deny)
                        _append_ledger_events(
                            ledger_path,
                            phase=phase,
                            outcome_stage="degraded",
                            details={
                                "fallback_reason": "bucket_a_precheck_deny",
                                "bucket_a_safety_override": True,
                                "python_baseline_ms": _PYTHON_BASELINE_MS,
                                "saved_ms": 0.0,
                                "binary_sha256": actual_sha256,
                            },
                        )
                        return 0

            # 8. Binary verified — spawn native binary.
            t0 = time.perf_counter()
            try:
                proc = subprocess.run(
                    _build_native_cmd(native_bin, phase),
                    input=raw_stdin,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=_NATIVE_TIMEOUT_S,
                    check=False,
                    creationflags=_WIN32_NO_WINDOW,
                )
            except subprocess.TimeoutExpired:
                _record_breaker_failure(breaker_path, reason="native_timeout")
                probe_completed = True
                return _fallback_and_emit(
                    phase,
                    raw_stdin,
                    ledger_path=ledger_path,
                    fallback_reason="native_timeout",
                    is_codex_or_claude=is_codex_or_claude,
                    extra_details={"binary_sha256": actual_sha256},
                )
            except OSError as exc:
                _record_breaker_failure(breaker_path, reason="native_spawn_error")
                probe_completed = True
                return _fallback_and_emit(
                    phase,
                    raw_stdin,
                    ledger_path=ledger_path,
                    fallback_reason="native_spawn_error",
                    is_codex_or_claude=is_codex_or_claude,
                    extra_details={
                        "binary_sha256": actual_sha256,
                        "error": f"{type(exc).__name__}",
                    },
                )

            native_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            if proc.returncode != 0:
                _record_breaker_failure(breaker_path, reason="native_exit_error")
                probe_completed = True
                return _fallback_and_emit(
                    phase,
                    raw_stdin,
                    ledger_path=ledger_path,
                    fallback_reason="native_exit_error",
                    is_codex_or_claude=is_codex_or_claude,
                    extra_details={
                        "binary_sha256": actual_sha256,
                        "returncode": proc.returncode,
                        "native_ms": native_ms,
                    },
                )

            try:
                stdout_text = proc.stdout.decode("utf-8", errors="strict")
                parsed_out = json.loads(stdout_text, parse_constant=_reject_json_constant)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                _record_breaker_failure(breaker_path, reason="native_invalid_json")
                probe_completed = True
                return _fallback_and_emit(
                    phase,
                    raw_stdin,
                    ledger_path=ledger_path,
                    fallback_reason="native_invalid_json",
                    is_codex_or_claude=is_codex_or_claude,
                    extra_details={
                        "binary_sha256": actual_sha256,
                        "native_ms": native_ms,
                    },
                )

            if not isinstance(parsed_out, dict):
                _record_breaker_failure(breaker_path, reason="native_invalid_json")
                probe_completed = True
                return _fallback_and_emit(
                    phase,
                    raw_stdin,
                    ledger_path=ledger_path,
                    fallback_reason="native_invalid_json",
                    is_codex_or_claude=is_codex_or_claude,
                    extra_details={
                        "binary_sha256": actual_sha256,
                        "native_ms": native_ms,
                    },
                )

            saved_ms = round(_PYTHON_BASELINE_MS - native_ms, 3)

            # Native binary succeeded (exit 0 + valid JSON dict + Bucket-A deny parity preserved).
            _record_breaker_success(breaker_path)
            probe_completed = True

            # P0-7: Enforce RED-zone shift staleness gate before forwarding any native allow.
            if phase == "pre-tool-use" and not _is_deny_response(parsed_out):
                parsed_in = json.loads(stdin_text, parse_constant=_reject_json_constant)
                if isinstance(parsed_in, dict):
                    dispatcher_mod = _load_sibling_module("pre_tool_use_dispatcher")
                    stale_deny = dispatcher_mod._run_shift_staleness_pre_tool_use(parsed_in)
                    if isinstance(stale_deny, dict) and _is_deny_response(stale_deny):
                        _emit_json_obj(stale_deny)
                        _append_ledger_events(
                            ledger_path,
                            phase=phase,
                            outcome_stage="effective",
                            details={
                                "native_ms": native_ms,
                                "python_baseline_ms": _PYTHON_BASELINE_MS,
                                "saved_ms": saved_ms,
                                "binary_sha256": actual_sha256,
                                "staleness_denied": True,
                            },
                        )
                        return 0

            _emit_json_str(stdout_text)
            _append_ledger_events(
                ledger_path,
                phase=phase,
                outcome_stage="effective",
                details={
                    "native_ms": native_ms,
                    "python_baseline_ms": _PYTHON_BASELINE_MS,
                    "saved_ms": saved_ms,
                    "binary_sha256": actual_sha256,
                },
            )
            return 0
        finally:
            if acquired_probe and not probe_completed:
                _trip_breaker_open(
                    breaker_path,
                    reason="half_open_probe_aborted",
                    immediate_open=False,
                )

    except Exception as exc:
        _log_stderr(f"unhandled shim error: {type(exc).__name__}: {exc}")
        try:
            resp = _run_python_fallback(phase, raw_stdin)
            _emit_json_obj(resp)
        except Exception as fb_exc:
            _log_stderr(f"double-failure fallback error: {type(fb_exc).__name__}: {fb_exc}")
            _emit_json_obj(
                _catastrophic_deny(
                    f"double failure ({type(exc).__name__} / {type(fb_exc).__name__})",
                    is_codex_or_claude=is_codex_or_claude,
                )
            )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
