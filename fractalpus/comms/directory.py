"""Comms v2 logical directory, address resolution, and durable inbox spooling.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fnmatch
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Iterator

from fractalpus.comms.envelope import (
    CommsEnvelopeV1,
    redact_payload,
    redact_secret_text,
)

try:
    from hooks._hook_envelope import (
        append_jsonl_locked as _hook_append_jsonl_locked,
        atomic_write_json as _hook_atomic_write_json,
        check_or_claim_receipt as _hook_check_or_claim_receipt,
        file_lock as _hook_file_lock,
        find_repo_root as _hook_find_repo_root,
        read_json_file as _hook_read_json_file,
        resolve_ops_dir as _hook_resolve_ops_dir,
        safe_cid as _hook_safe_cid,
    )
except ImportError:
    _hook_append_jsonl_locked = None  # type: ignore[assignment]
    _hook_atomic_write_json = None  # type: ignore[assignment]
    _hook_check_or_claim_receipt = None  # type: ignore[assignment]
    _hook_file_lock = None  # type: ignore[assignment]
    _hook_find_repo_root = None  # type: ignore[assignment]
    _hook_read_json_file = None  # type: ignore[assignment]
    _hook_resolve_ops_dir = None  # type: ignore[assignment]
    _hook_safe_cid = None  # type: ignore[assignment]

__all__ = [
    "StaleFencingTokenError",
    "resolve_comms_ops_dir",
    "load_directory",
    "register_entry",
    "unregister_entry",
    "subscribe_topic",
    "unsubscribe_topic",
    "rebind_logical_role",
    "get_rotation_journal",
    "discover_shift_cards",
    "resolve_address",
    "get_inbox_cursor",
    "is_idempotency_key_acked",
    "record_acked_idempotency_key",
    "spool_to_inbox",
    "list_inbox",
    "drain_inbox",
    "drain_urgent_inbox",
    "drain_inbox_for_session_start",
]

_DIRECTORY_FILENAME = "bus_directory.json"
_INBOX_DIRNAME = "bus_inbox"
_ROTATION_JOURNAL_FILENAME = "_rotation_journal.jsonl"
_LOCAL_THREAD_LOCKS_GUARD = threading.Lock()
_LOCAL_THREAD_LOCKS: dict[str, threading.Lock] = {}
_SAFE_CID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_MANIFEST_NAMES = frozenset({
    "manifest.json",
    "index.json",
    "bus_directory.json",
    "mission.json",
    "config.json",
})
_INACTIVE_SHIFT_CARD_STATES = frozenset({
    "retired",
    "archived",
    "completed",
    "closed",
    "done",
    "canceled",
    "cancelled",
    "dead",
    "superseded",
    "terminated",
})
_URGENT_KINDS = frozenset({
    "BLOCKED",
    "GLOB_REQUEST",
    "CONTRACT_CHANGE",
    "HEARTBEAT_ALERT",
    "HANDOFF",
})
_DEFAULT_TOPIC_SUBSCRIBERS: dict[str, list[str]] = {
    "#pr-ready": ["@cos"],
}


class StaleFencingTokenError(ValueError):
    """Raised when a stale fencing token or retired CID attempts to overwrite a leased role."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _emit_comms_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.comms.directory"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"comms:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _has_repo_root_marker(candidate: Path) -> bool:
    return (
        (candidate / ".ops").exists()
        or (candidate / ".git").exists()
        or (candidate / "fractalpus.config.json").is_file()
    )


def _find_repo_root(start: str | Path | None = None) -> Path:
    if start is not None:
        if _hook_find_repo_root is not None:
            return _hook_find_repo_root(start)
        origin = Path(start).resolve()
        if origin.is_file():
            origin = origin.parent
        for candidate in (origin, *origin.parents):
            if _has_repo_root_marker(candidate):
                return candidate
        return origin

    # When start is omitted, prefer the caller's cwd so standalone repos resolve
    # <repo>/.ops/bus_directory.json without requiring --ops-dir.
    cwd_origin = Path.cwd().resolve()
    if cwd_origin.is_file():
        cwd_origin = cwd_origin.parent
    for candidate in (cwd_origin, *cwd_origin.parents):
        if _has_repo_root_marker(candidate):
            return candidate

    fallback_origin = Path(__file__).resolve().parent
    if fallback_origin.is_file():
        fallback_origin = fallback_origin.parent
    for candidate in (fallback_origin, *fallback_origin.parents):
        if _has_repo_root_marker(candidate):
            return candidate
    return cwd_origin


def _resolve_ops_dir(repo_root: str | Path | None = None) -> Path:
    env_val = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_val:
        return Path(env_val).expanduser()
    if repo_root is not None and _hook_resolve_ops_dir is not None:
        return _hook_resolve_ops_dir(repo_root)
    return _find_repo_root(repo_root) / ".ops"


def _safe_cid(cid: str) -> str:
    if _hook_safe_cid is not None:
        return _hook_safe_cid(cid)
    if not isinstance(cid, str):
        cid = "" if cid is None else str(cid)
    cleaned = _SAFE_CID_RE.sub("_", cid)
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    cleaned = cleaned.strip("._-")
    if not cleaned:
        return "unknown"
    return cleaned[:128]


def _read_json_file(path: str | Path, default: Any = None) -> Any:
    if _hook_read_json_file is not None:
        return _hook_read_json_file(path, default=default)
    try:
        target = Path(path)
        if not target.is_file():
            return default
        raw_text = target.read_text(encoding="utf-8-sig")
    except (OSError, ValueError, UnicodeDecodeError, TypeError):
        return default
    cleaned = raw_text.lstrip("\ufeff").strip()
    if not cleaned:
        return default
    try:
        return json.loads(cleaned)
    except (json.JSONDecodeError, ValueError, TypeError):
        return default


def _get_local_thread_lock(lock_path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(str(lock_path)))
    with _LOCAL_THREAD_LOCKS_GUARD:
        lk = _LOCAL_THREAD_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _LOCAL_THREAD_LOCKS[key] = lk
        return lk


def _validate_timeout_s(value: Any, *, field_name: str = "timeout_s") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a non-negative finite number")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0.0:
        raise ValueError(f"{field_name} must be a non-negative finite number, got {value!r}")
    return parsed


@contextmanager
def _file_lock(lock_path: Path, timeout_s: float = 0.5) -> Iterator[None]:
    validated_timeout = _validate_timeout_s(timeout_s, field_name="timeout_s")
    target = Path(lock_path)
    tlock = _get_local_thread_lock(target)
    with tlock:
        if _hook_file_lock is not None:
            with _hook_file_lock(target, timeout_s=validated_timeout):
                yield
            return

        target.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + validated_timeout

        msvcrt_mod: Any = None
        fcntl_mod: Any = None
        if os.name == "nt":
            try:
                import msvcrt as msvcrt_mod  # type: ignore[import-not-found]
            except ImportError:
                msvcrt_mod = None
        else:
            try:
                import fcntl as fcntl_mod  # type: ignore[import-not-found]
            except ImportError:
                fcntl_mod = None

        if msvcrt_mod is not None:
            fh = open(target, "a+b")
            locked = False
            try:
                while True:
                    try:
                        fh.seek(0)
                        msvcrt_mod.locking(fh.fileno(), msvcrt_mod.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.01)
                yield
            finally:
                if locked:
                    try:
                        fh.seek(0)
                        msvcrt_mod.locking(fh.fileno(), msvcrt_mod.LK_UNLCK, 1)
                    except OSError:
                        pass
                fh.close()
            return

        if fcntl_mod is not None:
            fh = open(target, "a+b")
            locked = False
            try:
                while True:
                    try:
                        fcntl_mod.flock(fh.fileno(), fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.01)
                yield
            finally:
                if locked:
                    try:
                        fcntl_mod.flock(fh.fileno(), fcntl_mod.LOCK_UN)
                    except OSError:
                        pass
                fh.close()
            return

        fd: int | None = None
        acquired = False
        try:
            while True:
                try:
                    fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                    acquired = True
                    break
                except FileExistsError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.01)
                except OSError:
                    break
            yield
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if acquired:
                try:
                    target.unlink()
                except OSError:
                    pass


def _atomic_write_json(path: Path, data: Any, indent: int = 2) -> None:
    if _hook_atomic_write_json is not None:
        _hook_atomic_write_json(path, data, indent=indent)
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(data, ensure_ascii=False, indent=indent) + "\n").encode("utf-8")
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = tf.name
            tf.write(payload)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, str(target))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _sidecar_lock_path(path: str | Path) -> Path:
    """Return a hidden dotfile `.lock` path without ever double-appending `.lock`."""
    target = Path(path)
    if target.name.lower().endswith(".lock"):
        return target
    return target.parent / f".{target.name}.lock"


def _append_jsonl_locked(path: Path, record: dict[str, Any], lock_timeout_s: float = 0.5) -> None:
    validated_timeout = _validate_timeout_s(lock_timeout_s, field_name="lock_timeout_s")
    if _hook_append_jsonl_locked is not None:
        _hook_append_jsonl_locked(path, record, lock_timeout_s=validated_timeout)
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _sidecar_lock_path(target)
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    with _file_lock(lock_path, timeout_s=validated_timeout):
        with open(target, "ab") as fh:
            fh.write(line)
            fh.flush()


def _check_or_claim_receipt(
    spool_dir: Path,
    sha256_hex: str,
    receipt: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    if _hook_check_or_claim_receipt is not None:
        return _hook_check_or_claim_receipt(spool_dir, sha256_hex, receipt=receipt)
    spool = Path(spool_dir)
    key = re.sub(r"[^a-fA-F0-9]", "", str(sha256_hex or "")).lower() or _safe_cid(str(sha256_hex or ""))
    receipt_path = spool / f"{key}.json"
    if receipt_path.is_file():
        return (True, _read_json_file(receipt_path, default={}))
    if receipt is None:
        return (False, None)
    spool.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    try:
        fd = os.open(str(receipt_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return (True, _read_json_file(receipt_path, default={}))
    with os.fdopen(fd, "wb") as fh:
        fh.write(payload)
        fh.flush()
    return (False, receipt)


def resolve_comms_ops_dir(
    ops_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path:
    """Resolve the ops directory used for bus directory and inbox storage."""
    if ops_dir is not None and str(ops_dir).strip():
        return Path(ops_dir).expanduser()
    return _resolve_ops_dir(repo_root)


def _directory_path(ops_dir: str | Path | None = None) -> Path:
    return resolve_comms_ops_dir(ops_dir) / _DIRECTORY_FILENAME


def _directory_lock_path(ops_dir: str | Path | None = None) -> Path:
    return _sidecar_lock_path(_directory_path(ops_dir))


def _inbox_dir(ops_dir: str | Path | None = None) -> Path:
    return resolve_comms_ops_dir(ops_dir) / _INBOX_DIRNAME


def _inbox_file(recipient_key: str, ops_dir: str | Path | None = None) -> Path:
    return _inbox_dir(ops_dir) / f"{_safe_cid(recipient_key)}.jsonl"


def _inbox_cursor_file(recipient_key: str, ops_dir: str | Path | None = None) -> Path:
    return _inbox_dir(ops_dir) / f"{_safe_cid(recipient_key)}.cursor.json"


def _inbox_lock_file(recipient_key: str, ops_dir: str | Path | None = None) -> Path:
    return _sidecar_lock_path(_inbox_file(recipient_key, ops_dir))


def _rotation_journal_file(ops_dir: str | Path | None = None) -> Path:
    return _inbox_dir(ops_dir) / _ROTATION_JOURNAL_FILENAME


def _rotation_journal_lock_file(ops_dir: str | Path | None = None) -> Path:
    return _sidecar_lock_path(_rotation_journal_file(ops_dir))


def _atomic_write_text(path: Path, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = text.encode("utf-8")
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = tf.name
            tf.write(payload)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, str(target))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _empty_directory() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "updated_at_utc": _utc_now_iso(),
        "entries": {},
        "topics": {},
    }


def _normalize_topic(topic: str) -> str:
    cleaned = topic.strip().lower()
    if not cleaned:
        raise ValueError("Topic must be non-empty")
    return cleaned if cleaned.startswith("#") else f"#{cleaned}"


def _clean_str_list(values: list[str] | None) -> list[str]:
    if not values:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        if item is None:
            continue
        cleaned = redact_secret_text(str(item).strip(), max_len=500)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def load_directory(ops_dir: str | Path | None = None) -> dict[str, Any]:
    """Load `<ops_dir>/bus_directory.json`, returning a normalized directory dict."""
    raw = _read_json_file(_directory_path(ops_dir), default=None)
    if not isinstance(raw, dict):
        return _empty_directory()
    entries = raw.get("entries")
    topics = raw.get("topics")
    return {
        "schema_version": str(raw.get("schema_version") or "1.0"),
        "updated_at_utc": str(raw.get("updated_at_utc") or _utc_now_iso()),
        "entries": entries if isinstance(entries, dict) else {},
        "topics": topics if isinstance(topics, dict) else {},
    }


def _parse_positive_int(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer >= 1")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an integer >= 1") from exc
    if parsed < 1:
        raise ValueError(f"{field_name} must be >= 1, got {parsed}")
    return parsed


def _coerce_rotation_seq(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def _is_l0_entry(
    role_key: str,
    *,
    level: str = "",
    role: str = "",
    existing: dict[str, Any] | None = None,
) -> bool:
    if str(role_key or "").strip().lower() == "@l0":
        return True
    if str(level or "").strip().upper() == "L0":
        return True
    if str(role or "").strip().lower() in ("l0", "l0_orchestrator"):
        return True
    if isinstance(existing, dict):
        if str(existing.get("level") or "").strip().upper() == "L0":
            return True
        if str(existing.get("role") or "").strip().lower() in ("l0", "l0_orchestrator"):
            return True
    return False


def _max_journal_rotation_seq(ops_dir: str | Path | None = None) -> int:
    journal_path = _rotation_journal_file(ops_dir)
    if not journal_path.is_file():
        return 0
    max_rot_seq = 0
    for jrec in _read_jsonl_records(journal_path):
        rseq = _coerce_rotation_seq(jrec.get("rotation_seq"))
        if rseq > max_rot_seq:
            max_rot_seq = rseq
    return max_rot_seq


def register_entry(
    role_key: str,
    conversation_id: str,
    *,
    slot: str = "",
    role: str = "",
    level: str = "",
    parent_cid: str = "",
    owned_globs: list[str] | None = None,
    topics: list[str] | None = None,
    rotation_seq: int | None = None,
    expected_cid: str | None = None,
    force: bool = False,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Register or update a logical directory entry and optional topic subscriptions."""
    clean_key = redact_secret_text(str(role_key).strip(), max_len=240)
    clean_cid = redact_secret_text(str(conversation_id).strip(), max_len=240)
    if not clean_key:
        raise ValueError("role_key must be non-empty")
    if not clean_cid:
        raise ValueError("conversation_id must be non-empty")

    req_seq = _parse_positive_int(rotation_seq, field_name="rotation_seq") if rotation_seq is not None else None
    clean_expected_cid = (
        redact_secret_text(str(expected_cid).strip(), max_len=240)
        if expected_cid is not None and str(expected_cid).strip()
        else None
    )

    clean_slot = redact_secret_text(str(slot).strip(), max_len=240) if slot else ""
    clean_role = redact_secret_text(str(role).strip(), max_len=240) if role else ""
    clean_level = redact_secret_text(str(level).strip(), max_len=64) if level else ""
    clean_parent = redact_secret_text(str(parent_cid).strip(), max_len=240) if parent_cid else ""
    clean_globs = _clean_str_list(owned_globs)
    clean_topics = [_normalize_topic(t) for t in _clean_str_list(topics)]

    dir_path = _directory_path(ops_dir)
    with _file_lock(_directory_lock_path(ops_dir)):
        directory = load_directory(ops_dir)
        existing = directory["entries"].get(clean_key)
        previous_cids: list[str] = []
        preserved_rebound_at_utc = ""
        existing_fenced_at_utc = ""
        current_seq = 0
        old_cid = ""
        if isinstance(existing, dict):
            prev = existing.get("previous_cids")
            if isinstance(prev, list):
                previous_cids = [str(c) for c in prev if c]
            old_cid = str(existing.get("conversation_id") or "").strip()
            current_seq = _coerce_rotation_seq(existing.get("rotation_seq"))
            raw_fenced = existing.get("fenced_at_utc")
            if isinstance(raw_fenced, str) and raw_fenced.strip():
                existing_fenced_at_utc = raw_fenced.strip()

        is_fenced = (
            _is_l0_entry(
                clean_key,
                level=clean_level,
                role=clean_role,
                existing=existing if isinstance(existing, dict) else None,
            )
            or current_seq >= 1
        )
        now = _utc_now_iso()

        if isinstance(existing, dict) and old_cid:
            if clean_expected_cid is not None and old_cid != clean_expected_cid and not force:
                raise StaleFencingTokenError(
                    f"Active lease mismatch for {clean_key}: expected_cid={clean_expected_cid!r}, current={old_cid!r}"
                )
            if old_cid != clean_cid:
                if req_seq is not None and current_seq > 0 and req_seq <= current_seq and not force:
                    raise StaleFencingTokenError(
                        f"Stale rotation_seq {req_seq} for {clean_key} (current={current_seq})"
                    )
                if is_fenced and clean_cid in previous_cids and not force:
                    raise StaleFencingTokenError(
                        f"Retired/superseded CID {clean_cid!r} cannot reclaim {clean_key} (active={old_cid!r})"
                    )
                if (
                    is_fenced
                    and current_seq >= 1
                    and req_seq is None
                    and not force
                    and clean_expected_cid is None
                ):
                    raise StaleFencingTokenError(
                        f"Cannot overwrite active leased {clean_key} (active={old_cid!r}, rotation_seq={current_seq}) "
                        f"with {clean_cid!r} without a strictly newer rotation_seq"
                    )
                if old_cid not in previous_cids:
                    previous_cids.append(old_cid)
                if req_seq is not None:
                    next_seq = max(req_seq, current_seq + 1) if force else req_seq
                else:
                    next_seq = current_seq + 1
                fenced_at_utc = now
            else:
                if req_seq is not None and req_seq < current_seq and not force:
                    raise StaleFencingTokenError(
                        f"Stale rotation_seq {req_seq} for {clean_key} (current={current_seq})"
                    )
                next_seq = req_seq if req_seq is not None else max(current_seq, 1)
                fenced_at_utc = existing_fenced_at_utc or now
                raw_rebound = existing.get("rebound_at_utc")
                if isinstance(raw_rebound, str) and raw_rebound.strip():
                    preserved_rebound_at_utc = raw_rebound.strip()
        else:
            next_seq = req_seq if req_seq is not None else 1
            fenced_at_utc = now

        entry: dict[str, Any] = {
            "role_key": clean_key,
            "conversation_id": clean_cid,
            "slot": clean_slot,
            "role": clean_role,
            "level": clean_level,
            "parent_cid": clean_parent,
            "owned_globs": clean_globs,
            "topics": clean_topics,
            "previous_cids": previous_cids,
            "rotation_seq": next_seq,
            "lease_cid": clean_cid,
            "fenced_at_utc": fenced_at_utc,
            "updated_at_utc": now,
        }
        if preserved_rebound_at_utc:
            entry["rebound_at_utc"] = preserved_rebound_at_utc
        directory["entries"][clean_key] = entry

        for topic in clean_topics:
            subs = directory["topics"].get(topic)
            if not isinstance(subs, list):
                subs = []
            if clean_key not in subs:
                subs.append(clean_key)
            directory["topics"][topic] = subs

        directory["updated_at_utc"] = now
        _atomic_write_json(dir_path, directory)
    _emit_comms_decision_effect(
        action="register_entry",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/directory.py:register_entry",
        before="unregistered_or_prior",
        after=f"registered:{clean_cid}",
        receipt_id=f"{clean_key}:{clean_cid}",
        effective=True,
        ops_dir=ops_dir,
    )
    return entry


def unregister_entry(
    key_or_cid: str,
    *,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Remove directory entry matching `key_or_cid` (by role_key or conversation_id)."""
    target = str(key_or_cid).strip()
    removed: list[str] = []
    dir_path = _directory_path(ops_dir)
    with _file_lock(_directory_lock_path(ops_dir)):
        directory = load_directory(ops_dir)
        entries = directory["entries"]
        to_delete = [
            k
            for k, v in entries.items()
            if k == target or (isinstance(v, dict) and str(v.get("conversation_id") or "") == target)
        ]
        for k in to_delete:
            entries.pop(k, None)
            removed.append(k)

        removed_set = set(removed) | {target}
        for topic, subs in list(directory["topics"].items()):
            if isinstance(subs, list):
                directory["topics"][topic] = [s for s in subs if s not in removed_set]

        if removed:
            directory["updated_at_utc"] = _utc_now_iso()
            _atomic_write_json(dir_path, directory)
    _emit_comms_decision_effect(
        action="unregister_entry",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/directory.py:unregister_entry",
        before="registered",
        after=f"removed:{len(removed)}",
        receipt_id=target,
        effective=bool(removed),
        ops_dir=ops_dir,
    )
    return {"removed": removed, "count": len(removed)}


def subscribe_topic(
    topic: str,
    subscriber: str,
    *,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Subscribe `subscriber` to `topic` (unbounded subscriber list)."""
    norm_topic = _normalize_topic(topic)
    clean_sub = redact_secret_text(str(subscriber).strip(), max_len=240)
    if not clean_sub:
        raise ValueError("subscriber must be non-empty")

    dir_path = _directory_path(ops_dir)
    with _file_lock(_directory_lock_path(ops_dir)):
        directory = load_directory(ops_dir)
        subs = directory["topics"].get(norm_topic)
        if not isinstance(subs, list):
            subs = []
        if clean_sub not in subs:
            subs.append(clean_sub)
        directory["topics"][norm_topic] = subs
        directory["updated_at_utc"] = _utc_now_iso()
        _atomic_write_json(dir_path, directory)
    _emit_comms_decision_effect(
        action="subscribe_topic",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/directory.py:subscribe_topic",
        before="unsubscribed_or_existing",
        after=f"subscribers:{len(subs)}",
        receipt_id=f"{norm_topic}:{clean_sub}",
        effective=True,
        ops_dir=ops_dir,
    )
    return {"topic": norm_topic, "subscribers": list(subs)}


def unsubscribe_topic(
    topic: str,
    subscriber: str,
    *,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Unsubscribe `subscriber` from `topic`."""
    norm_topic = _normalize_topic(topic)
    clean_sub = str(subscriber).strip()
    dir_path = _directory_path(ops_dir)
    removed_sub = False
    with _file_lock(_directory_lock_path(ops_dir)):
        directory = load_directory(ops_dir)
        subs = directory["topics"].get(norm_topic)
        if isinstance(subs, list):
            new_subs = [s for s in subs if s != clean_sub]
            removed_sub = len(new_subs) != len(subs)
            subs = new_subs
            directory["topics"][norm_topic] = subs
            directory["updated_at_utc"] = _utc_now_iso()
            _atomic_write_json(dir_path, directory)
        else:
            subs = []
    _emit_comms_decision_effect(
        action="unsubscribe_topic",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/directory.py:unsubscribe_topic",
        before="subscribed" if removed_sub else "unsubscribed",
        after=f"subscribers:{len(subs)}",
        receipt_id=f"{norm_topic}:{clean_sub}",
        effective=removed_sub,
        ops_dir=ops_dir,
    )
    return {"topic": norm_topic, "subscribers": list(subs)}


def _normalize_cursor(raw: Any, recipient_key: str) -> dict[str, Any]:
    clean_recipient = redact_secret_text(str(recipient_key).strip(), max_len=240)
    if not isinstance(raw, dict):
        return {
            "schema_version": "1.0",
            "recipient_key": clean_recipient,
            "last_seq": 0,
            "last_acked_seq": 0,
            "acked_idempotency_keys": [],
            "updated_at_utc": _utc_now_iso(),
        }
    try:
        last_seq = max(0, int(raw.get("last_seq") or 0))
    except (TypeError, ValueError):
        last_seq = 0
    try:
        last_acked_seq = max(0, int(raw.get("last_acked_seq") or 0))
    except (TypeError, ValueError):
        last_acked_seq = 0
    raw_acked = raw.get("acked_idempotency_keys")
    acked: list[str] = []
    seen: set[str] = set()
    if isinstance(raw_acked, list):
        for item in raw_acked:
            if item is None:
                continue
            cleaned = str(item).strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                acked.append(cleaned)
    return {
        "schema_version": str(raw.get("schema_version") or "1.0"),
        "recipient_key": str(raw.get("recipient_key") or clean_recipient),
        "last_seq": last_seq,
        "last_acked_seq": last_acked_seq,
        "acked_idempotency_keys": acked,
        "updated_at_utc": str(raw.get("updated_at_utc") or _utc_now_iso()),
    }


def get_inbox_cursor(
    recipient_key: str,
    *,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Read-only normalized inbox cursor for `recipient_key` without writing if absent."""
    clean_recipient = redact_secret_text(str(recipient_key).strip(), max_len=240)
    raw = _read_json_file(_inbox_cursor_file(clean_recipient, ops_dir), default=None)
    return _normalize_cursor(raw, clean_recipient)


def is_idempotency_key_acked(
    recipient_key: str,
    idempotency_key: str,
    *,
    ops_dir: str | Path | None = None,
) -> bool:
    """Return True if `idempotency_key` is already recorded as acked for `recipient_key`."""
    clean_idem = str(idempotency_key or "").strip()
    if not clean_idem:
        return False
    cursor = get_inbox_cursor(recipient_key, ops_dir=ops_dir)
    return clean_idem in cursor["acked_idempotency_keys"]


def record_acked_idempotency_key(
    recipient_key: str,
    idempotency_key: str,
    *,
    ops_dir: str | Path | None = None,
) -> bool:
    """Atomically record `idempotency_key` as acked; returns True if already acked, False if newly recorded."""
    clean_recipient = redact_secret_text(str(recipient_key).strip(), max_len=240)
    clean_idem = str(idempotency_key or "").strip()
    if not clean_recipient or not clean_idem:
        return False
    cursor_path = _inbox_cursor_file(clean_recipient, ops_dir)
    lock_path = _inbox_lock_file(clean_recipient, ops_dir)
    with _file_lock(lock_path):
        cursor = _normalize_cursor(_read_json_file(cursor_path, default=None), clean_recipient)
        if clean_idem in cursor["acked_idempotency_keys"]:
            return True
        cursor["acked_idempotency_keys"].append(clean_idem)
        cursor["updated_at_utc"] = _utc_now_iso()
        _atomic_write_json(cursor_path, cursor)
    return False


def _merge_acked_keys_into_cursor(
    target_key: str,
    keys_to_merge: list[str],
    *,
    ops_dir: str | Path | None = None,
) -> list[str]:
    clean_target = redact_secret_text(str(target_key).strip(), max_len=240)
    if not clean_target:
        return []
    cursor_path = _inbox_cursor_file(clean_target, ops_dir)
    lock_path = _inbox_lock_file(clean_target, ops_dir)
    with _file_lock(lock_path):
        cursor = _normalize_cursor(_read_json_file(cursor_path, default=None), clean_target)
        existing_set = set(cursor["acked_idempotency_keys"])
        changed = False
        for k in keys_to_merge:
            clean_k = str(k or "").strip()
            if clean_k and clean_k not in existing_set:
                existing_set.add(clean_k)
                cursor["acked_idempotency_keys"].append(clean_k)
                changed = True
        if changed:
            cursor["updated_at_utc"] = _utc_now_iso()
            _atomic_write_json(cursor_path, cursor)
        return list(cursor["acked_idempotency_keys"])


def get_rotation_journal(
    ops_dir: str | Path | None = None,
    *,
    role_key: str | None = None,
) -> list[dict[str, Any]]:
    """Read append-only logical role rotation journal records, optionally filtered by `role_key`."""
    records = _read_jsonl_records(_rotation_journal_file(ops_dir))
    if role_key is not None and str(role_key).strip():
        target = str(role_key).strip().lower()
        return [r for r in records if str(r.get("role_key") or "").strip().lower() == target]
    return records


def rebind_logical_role(
    role_key: str,
    new_cid: str,
    *,
    old_cid: str | None = None,
    slot: str | None = None,
    parent_cid: str | None = None,
    rotation_seq: int | None = None,
    expected_rotation_seq: int | None = None,
    expected_cid: str | None = None,
    force: bool = False,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Atomically rebind `role_key` to `new_cid`, migrating undrained envelopes and logging rotation."""
    clean_key = redact_secret_text(str(role_key).strip(), max_len=240)
    clean_new_cid = redact_secret_text(str(new_cid).strip(), max_len=240)
    if not clean_key:
        raise ValueError("role_key must be non-empty")
    if not clean_new_cid:
        raise ValueError("new_cid must be non-empty")

    req_seq = _parse_positive_int(rotation_seq, field_name="rotation_seq") if rotation_seq is not None else None
    exp_seq = (
        _parse_positive_int(expected_rotation_seq, field_name="expected_rotation_seq")
        if expected_rotation_seq is not None
        else None
    )
    clean_old_cid = (
        redact_secret_text(str(old_cid).strip(), max_len=240)
        if old_cid is not None and str(old_cid).strip()
        else ""
    )
    clean_expected_cid = (
        redact_secret_text(str(expected_cid).strip(), max_len=240)
        if expected_cid is not None and str(expected_cid).strip()
        else ""
    )

    clean_slot = (
        redact_secret_text(str(slot).strip(), max_len=240)
        if slot is not None and str(slot).strip()
        else None
    )
    clean_parent_cid = (
        redact_secret_text(str(parent_cid).strip(), max_len=240)
        if parent_cid is not None and str(parent_cid).strip()
        else None
    )

    dir_path = _directory_path(ops_dir)
    prior_cid = ""
    slot_source_keys: list[str] = []
    persisted_rotation_seq = 1
    with _file_lock(_directory_lock_path(ops_dir)):
        directory = load_directory(ops_dir)
        existing = directory["entries"].get(clean_key)
        now = _utc_now_iso()
        prior_slot = ""
        with _file_lock(_rotation_journal_lock_file(ops_dir)):
            journal_seq = _max_journal_rotation_seq(ops_dir)

        if isinstance(existing, dict):
            entry = dict(existing)
            prior_slot = str(entry.get("slot") or "").strip()
            previous_cids = [str(c) for c in entry.get("previous_cids", []) if c]
            prior = str(entry.get("conversation_id") or "").strip()
            current_entry_seq = _coerce_rotation_seq(entry.get("rotation_seq"))
            is_idempotent_retry = bool(
                prior
                and prior == clean_new_cid
                and clean_old_cid
                and clean_old_cid in previous_cids
            )

            if exp_seq is not None and current_entry_seq != exp_seq and not force:
                raise StaleFencingTokenError(
                    f"Expected rotation_seq {exp_seq} for {clean_key}, but current is {current_entry_seq}"
                )
            if req_seq is not None and req_seq <= current_entry_seq and not force:
                raise StaleFencingTokenError(
                    f"Stale rotation_seq {req_seq} for {clean_key} (current={current_entry_seq})"
                )
            if clean_expected_cid and prior and prior != clean_expected_cid and not force:
                raise StaleFencingTokenError(
                    f"Active lease mismatch for {clean_key}: expected_cid={clean_expected_cid!r}, current={prior!r}"
                )
            if clean_old_cid and prior and prior != clean_old_cid and not is_idempotent_retry and not force:
                raise StaleFencingTokenError(
                    f"Active lease mismatch for {clean_key}: old_cid={clean_old_cid!r}, current={prior!r}"
                )
            if clean_new_cid in previous_cids and not force:
                raise StaleFencingTokenError(
                    f"Retired/superseded CID {clean_new_cid!r} cannot reclaim {clean_key} (active={prior!r})"
                )

            base_seq = max(current_entry_seq, journal_seq)
            if req_seq is not None:
                next_seq = max(req_seq, base_seq + 1) if force else max(req_seq, journal_seq + 1)
            else:
                next_seq = base_seq + 1
            persisted_rotation_seq = next_seq

            prior_cid = redact_secret_text(prior or clean_old_cid, max_len=240)
            for candidate in (prior, clean_old_cid):
                c = redact_secret_text(str(candidate).strip(), max_len=240) if candidate else ""
                if c and c != clean_new_cid and c not in previous_cids:
                    previous_cids.append(c)
            entry["role_key"] = clean_key
            entry["conversation_id"] = clean_new_cid
            if clean_slot is not None:
                entry["slot"] = clean_slot
            if clean_parent_cid is not None:
                entry["parent_cid"] = clean_parent_cid
            entry["previous_cids"] = previous_cids
            entry["rotation_seq"] = persisted_rotation_seq
            entry["lease_cid"] = clean_new_cid
            entry["fenced_at_utc"] = now
            entry["rebound_at_utc"] = now
            entry["updated_at_utc"] = now
        else:
            if exp_seq is not None and not force:
                raise StaleFencingTokenError(
                    f"Expected rotation_seq {exp_seq} for {clean_key}, but entry does not exist"
                )
            if req_seq is not None:
                next_seq = max(req_seq, journal_seq + 1)
            else:
                next_seq = journal_seq + 1
            persisted_rotation_seq = next_seq

            previous_cids = []
            if clean_old_cid:
                prior_cid = clean_old_cid
                if clean_old_cid != clean_new_cid:
                    previous_cids.append(clean_old_cid)
            entry = {
                "role_key": clean_key,
                "conversation_id": clean_new_cid,
                "slot": clean_slot or "",
                "role": "",
                "level": "",
                "parent_cid": clean_parent_cid or "",
                "owned_globs": [],
                "topics": [],
                "previous_cids": previous_cids,
                "rotation_seq": persisted_rotation_seq,
                "lease_cid": clean_new_cid,
                "fenced_at_utc": now,
                "rebound_at_utc": now,
                "updated_at_utc": now,
            }

        pending_migration_slots: list[str] = []
        if isinstance(existing, dict):
            raw_pending = existing.get("pending_migration_slots")
            if isinstance(raw_pending, list):
                pending_migration_slots = [str(s).strip() for s in raw_pending if str(s).strip()]

        if prior_slot and clean_slot is not None and clean_slot != prior_slot:
            if prior_slot not in pending_migration_slots:
                pending_migration_slots.append(prior_slot)

        def _slot_lane_keys(slot_val: str) -> list[str]:
            # Always preserve the exact `@lane:{slot}` mapping used by resolution/draining.
            exact = f"@lane:{slot_val}"
            lower = exact.lower()
            return [exact] if lower == exact else [exact, lower]

        migrated_pending_slots: list[str] = []
        remaining_pending_slots: list[str] = []
        for cand_slot in pending_migration_slots:
            cand_lower = cand_slot.lower()
            cand_lane_lower = f"@lane:{cand_slot}".lower()
            slot_shared = any(
                other_key != clean_key
                and isinstance(other_entry, dict)
                and (
                    str(other_entry.get("slot") or "").strip().lower() == cand_lower
                    or str(other_key).strip().lower() == cand_lane_lower
                )
                for other_key, other_entry in directory["entries"].items()
            )
            if slot_shared:
                continue
            migrated_pending_slots.append(cand_slot)
            remaining_pending_slots.append(cand_slot)
            slot_source_keys.extend(_slot_lane_keys(cand_slot))

        if remaining_pending_slots:
            entry["pending_migration_slots"] = remaining_pending_slots
        else:
            entry.pop("pending_migration_slots", None)

        directory["entries"][clean_key] = entry
        directory["updated_at_utc"] = now
        _atomic_write_json(dir_path, directory)

    # 2. Gather source keys (previous_cids + clean_key + uniquely owned prior slot(s)),
    #    deduplicated by normalized inbox file path and excluding the destination inbox path.
    dst_inbox = _inbox_file(clean_new_cid, ops_dir)
    dst_cursor_path = _inbox_cursor_file(clean_new_cid, ops_dir)
    dst_lock_path = _inbox_lock_file(clean_new_cid, ops_dir)

    def _norm_path(p: Path) -> str:
        try:
            return os.path.normcase(str(p.resolve()))
        except OSError:
            return os.path.normcase(os.path.abspath(str(p)))

    dst_norm = _norm_path(dst_inbox)
    source_keys: list[str] = []
    seen_source_paths: set[str] = {dst_norm}
    for sk in [*previous_cids, clean_key, *slot_source_keys]:
        clean_sk = str(sk or "").strip()
        if not clean_sk or clean_sk == clean_new_cid:
            continue
        sk_norm = _norm_path(_inbox_file(clean_sk, ops_dir))
        if sk_norm in seen_source_paths:
            continue
        seen_source_paths.add(sk_norm)
        source_keys.append(clean_sk)

    # Merge acked_idempotency_keys lineage from all source keys into new_cid's cursor
    inherited_acked: list[str] = []
    for sk in source_keys:
        src_cursor = get_inbox_cursor(sk, ops_dir=ops_dir)
        inherited_acked.extend(src_cursor["acked_idempotency_keys"])
    if inherited_acked:
        _merge_acked_keys_into_cursor(clean_new_cid, inherited_acked, ops_dir=ops_dir)

    # 3. Atomically migrate undrained spooled envelopes from source keys into new_cid's inbox.
    #    Hold all involved inbox locks in deterministic sorted path order so concurrent appends
    #    cannot land between snapshot and cleanup.
    from contextlib import ExitStack

    migrated_count = 0
    candidate_sources: list[tuple[str, str, Path, Path]] = []
    for sk in source_keys:
        src_path = _inbox_file(sk, ops_dir)
        if src_path.is_file():
            candidate_sources.append((_norm_path(src_path), sk, src_path, _inbox_lock_file(sk, ops_dir)))

    if candidate_sources:
        lock_targets = sorted(
            [(_norm_path(dst_lock_path), dst_lock_path), *[(_norm_path(lp), lp) for _, _, _, lp in candidate_sources]],
            key=lambda item: item[0],
        )
        seen_lock_paths: set[str] = set()
        with ExitStack() as stack:
            for norm_lp, lp in lock_targets:
                if norm_lp in seen_lock_paths:
                    continue
                seen_lock_paths.add(norm_lp)
                stack.enter_context(_file_lock(lp))

            source_records_by_path: list[tuple[Path, list[dict[str, Any]]]] = []
            for _norm_sp, _sk, src_path, _lp in candidate_sources:
                recs = _read_jsonl_records(src_path)
                if recs:
                    source_records_by_path.append((src_path, recs))

            if source_records_by_path:
                dst_inbox.parent.mkdir(parents=True, exist_ok=True)
                dst_cursor = _normalize_cursor(
                    _read_json_file(dst_cursor_path, default=None),
                    clean_new_cid,
                )
                dst_existing = _read_jsonl_records(dst_inbox)
                existing_idems: set[str] = set(dst_cursor["acked_idempotency_keys"])
                max_seq = int(dst_cursor["last_seq"])
                for item in dst_existing:
                    try:
                        item_seq = int(item.get("seq") or 0)
                    except (TypeError, ValueError):
                        item_seq = 0
                    if item_seq > max_seq:
                        max_seq = item_seq
                    idem = _extract_record_idem(item)
                    if idem:
                        existing_idems.add(idem)

                lines_to_append: list[bytes] = []
                for _src_path, recs in source_records_by_path:
                    for rec in recs:
                        idem = _extract_record_idem(rec)
                        if idem and idem in existing_idems:
                            continue
                        if idem:
                            existing_idems.add(idem)
                        max_seq += 1
                        migrated_rec = dict(rec)
                        migrated_rec["seq"] = max_seq
                        migrated_rec["recipient_key"] = clean_new_cid
                        migrated_rec["logical_key"] = clean_key
                        lines_to_append.append(
                            (json.dumps(redact_payload(migrated_rec), ensure_ascii=False) + "\n").encode("utf-8")
                        )
                        migrated_count += 1

                if lines_to_append:
                    with open(dst_inbox, "ab") as fh:
                        for line in lines_to_append:
                            fh.write(line)
                        fh.flush()
                        try:
                            os.fsync(fh.fileno())
                        except OSError:
                            pass
                    dst_cursor["last_seq"] = max_seq
                    dst_cursor["updated_at_utc"] = _utc_now_iso()
                    _atomic_write_json(dst_cursor_path, dst_cursor)

                # Clear/unlink migrated source inbox files WHILE still holding their locks
                for src_path, _recs in source_records_by_path:
                    if src_path.is_file():
                        try:
                            src_path.unlink()
                        except OSError:
                            with open(src_path, "wb") as fh:
                                fh.truncate(0)

    # Clear pending_migration_slots only after migration succeeded without exception.
    if migrated_pending_slots:
        with _file_lock(_directory_lock_path(ops_dir)):
            directory = load_directory(ops_dir)
            cur = directory["entries"].get(clean_key)
            if isinstance(cur, dict):
                cur_pending = [
                    str(s).strip()
                    for s in (cur.get("pending_migration_slots") or [])
                    if str(s).strip() and str(s).strip() not in migrated_pending_slots
                ]
                if cur_pending:
                    cur["pending_migration_slots"] = cur_pending
                else:
                    cur.pop("pending_migration_slots", None)
                directory["entries"][clean_key] = cur
                _atomic_write_json(dir_path, directory)
                entry = dict(cur)

    # 4. Append monotonic redacted rotation journal entry
    journal_path = _rotation_journal_file(ops_dir)
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(_rotation_journal_lock_file(ops_dir)):
        max_rot_seq = _max_journal_rotation_seq(ops_dir)
        journal_rotation_seq = max_rot_seq + 1
        journal_entry = redact_payload({
            "rotation_seq": journal_rotation_seq,
            "entry_rotation_seq": persisted_rotation_seq,
            "role_key": clean_key,
            "old_cid": prior_cid,
            "new_cid": clean_new_cid,
            "slot": str(entry.get("slot") or ""),
            "parent_cid": str(entry.get("parent_cid") or ""),
            "previous_cids": list(previous_cids),
            "rebound_at_utc": now,
            "migrated_count": migrated_count,
        })
        jline = (json.dumps(journal_entry, ensure_ascii=False) + "\n").encode("utf-8")
        with open(journal_path, "ab") as fh:
            fh.write(jline)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass

    result = dict(entry)
    result["rotation_seq"] = persisted_rotation_seq
    result["journal_rotation_seq"] = journal_rotation_seq
    result["migrated_count"] = migrated_count
    _emit_comms_decision_effect(
        action="rebind_logical_role",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/directory.py:rebind_logical_role",
        before=prior_cid or "unbound",
        after=clean_new_cid,
        receipt_id=f"{clean_key}:rot:{persisted_rotation_seq}",
        effective=True,
        ops_dir=ops_dir,
    )
    return result


def _is_active_shift_card(card: dict[str, Any]) -> bool:
    if not isinstance(card, dict):
        return False
    if bool(card.get("archived")):
        return False
    if str(card.get("retired_utc") or card.get("archived_utc") or "").strip():
        return False
    if str(card.get("status") or "").strip().lower() in _INACTIVE_SHIFT_CARD_STATES:
        return False
    if str(card.get("state") or "").strip().lower() in _INACTIVE_SHIFT_CARD_STATES:
        return False
    if str(card.get("successor_cid") or "").strip():
        return False
    return True


def _extract_card_cid(card: dict[str, Any]) -> str:
    for key in ("conversation_id", "conversationId", "cid"):
        val = card.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def discover_shift_cards(
    ops_dir: str | Path | None = None,
    *,
    extra_shifts_dirs: list[Path] | None = None,
    include_inactive: bool = False,
) -> list[dict[str, Any]]:
    """Discover valid shift card JSON files across standard and extra shifts directories."""
    resolved_ops = resolve_comms_ops_dir(ops_dir)
    if ops_dir is not None and str(ops_dir).strip():
        candidate_dirs: list[Path] = [resolved_ops / "shifts"]
    else:
        repo_root = _find_repo_root()
        candidate_dirs = [resolved_ops / "shifts"]
        env_ops_root = os.environ.get("FRACTALPUS_OPS_ROOT", "").strip()
        if env_ops_root:
            candidate_dirs.append(Path(env_ops_root).expanduser() / "shifts")
        candidate_dirs.append(repo_root / ".ops" / "shifts")
    if extra_shifts_dirs:
        candidate_dirs.extend(Path(d) for d in extra_shifts_dirs)

    seen_dirs: set[str] = set()
    cards_by_cid: dict[str, dict[str, Any]] = {}

    for shifts_dir in candidate_dirs:
        try:
            norm_dir = str(shifts_dir.resolve())
        except OSError:
            norm_dir = str(shifts_dir)
        if norm_dir in seen_dirs:
            continue
        seen_dirs.add(norm_dir)
        if not shifts_dir.is_dir():
            continue

        try:
            json_files = sorted(shifts_dir.glob("*.json"))
        except OSError:
            continue

        for card_path in json_files:
            if card_path.name.lower() in _MANIFEST_NAMES:
                continue
            if "manifest" in card_path.name.lower():
                continue
            data = _read_json_file(card_path, default=None)
            if not isinstance(data, dict):
                continue
            if not include_inactive and not _is_active_shift_card(data):
                continue
            cid = _extract_card_cid(data)
            if not cid:
                continue
            if cid not in cards_by_cid:
                card_copy = dict(data)
                card_copy["_source_path"] = str(card_path)
                cards_by_cid[cid] = card_copy

    return list(cards_by_cid.values())


def _norm_path(p: str) -> str:
    return p.replace("\\", "/").lstrip("./").strip()


def _glob_matches(owned_glob: str, target: str) -> bool:
    g = _norm_path(owned_glob)
    t = _norm_path(target)
    if not g or not t:
        return False
    if g == t:
        return True
    if fnmatch.fnmatch(t, g) or fnmatch.fnmatch(g, t):
        return True
    # Handle directory/glob prefixes like "fractalpus/comms/**" matching "fractalpus/comms/envelope.py"
    prefix = g.rstrip("*").rstrip("/")
    if prefix and (t == prefix or t.startswith(prefix + "/")):
        return True
    t_prefix = t.rstrip("*").rstrip("/")
    if t_prefix and (g == t_prefix or g.startswith(t_prefix + "/")):
        return True
    return False


def _entry_to_recipient(
    logical_key: str,
    entry: dict[str, Any],
    source: str,
) -> dict[str, Any] | None:
    cid = str(entry.get("conversation_id") or "").strip()
    if not cid:
        return None
    rec: dict[str, Any] = {
        "conversation_id": cid,
        "logical_key": logical_key,
        "slot": str(entry.get("slot") or ""),
        "role": str(entry.get("role") or ""),
        "source": source,
    }
    rot_seq = _coerce_rotation_seq(entry.get("rotation_seq"))
    if rot_seq >= 1:
        rec["rotation_seq"] = rot_seq
    return rec


def _card_to_recipient(card: dict[str, Any], logical_key: str, source: str) -> dict[str, Any] | None:
    cid = _extract_card_cid(card)
    if not cid:
        return None
    slot = str(card.get("slot") or card.get("lane") or "")
    role = str(card.get("role") or "")
    return {
        "conversation_id": cid,
        "logical_key": logical_key,
        "slot": slot,
        "role": role,
        "source": source,
    }


def _card_owned_globs(card: dict[str, Any]) -> list[str]:
    for key in ("owned_globs", "owned_files", "globs"):
        val = card.get(key)
        if isinstance(val, list):
            return [str(x) for x in val if x]
    return []


def resolve_address(
    address: str,
    *,
    sender_cid: str = "",
    ops_dir: str | Path | None = None,
    shifts_dirs: list[Path] | None = None,
) -> list[dict[str, Any]]:
    """Resolve a logical address, topic, owner glob, or raw UUID to deduplicated recipients."""
    raw_addr = str(address or "").strip()
    if not raw_addr:
        return []

    directory = load_directory(ops_dir)
    entries: dict[str, Any] = directory.get("entries", {})
    topics_map: dict[str, Any] = directory.get("topics", {})
    cards = discover_shift_cards(ops_dir, extra_shifts_dirs=shifts_dirs)

    active_dir_cids = {
        str(e.get("conversation_id") or "").strip()
        for e in entries.values()
        if isinstance(e, dict) and str(e.get("conversation_id") or "").strip()
    }
    superseded_cids = {
        str(c).strip()
        for e in entries.values()
        if isinstance(e, dict)
        for c in (e.get("previous_cids") or [])
        if str(c).strip()
    } - active_dir_cids
    active_cards = [
        c for c in cards
        if _is_active_shift_card(c) and _extract_card_cid(c) not in superseded_cids
    ]

    def _follow_parent_lineage(cid_candidate: str) -> str:
        current = cid_candidate.strip()
        seen_lineage: set[str] = set()
        while current and current not in active_dir_cids and current not in seen_lineage:
            seen_lineage.add(current)
            next_cid = ""
            for entry in entries.values():
                if not isinstance(entry, dict):
                    continue
                prev_list = [str(c).strip() for c in (entry.get("previous_cids") or []) if str(c).strip()]
                if current in prev_list:
                    live_cid = str(entry.get("conversation_id") or "").strip()
                    if live_cid:
                        next_cid = live_cid
                        break
            if not next_cid or next_cid == current:
                break
            current = next_cid
        return current

    def _resolve_inner(addr: str, visited: set[str]) -> list[dict[str, Any]]:
        norm_key = addr.strip()
        if not norm_key:
            return []
        visit_token = norm_key.lower()
        if visit_token in visited:
            return []
        visited = visited | {visit_token}

        results: list[dict[str, Any]] = []
        low = norm_key.lower()

        # 1. Topic fan-out: #<topic>
        if norm_key.startswith("#"):
            subs = topics_map.get(low)
            if not isinstance(subs, list) or not subs:
                subs = _DEFAULT_TOPIC_SUBSCRIBERS.get(low, [])
            for sub in subs:
                results.extend(_resolve_inner(str(sub), visited))
            return results

        # 2. Raw UUID passthrough
        if _UUID_RE.match(norm_key):
            # Enrich from directory or active shift cards if known
            for k, entry in entries.items():
                if isinstance(entry, dict) and str(entry.get("conversation_id") or "") == norm_key:
                    rec = _entry_to_recipient(k, entry, "directory")
                    if rec is not None:
                        return [rec]
            for card in active_cards:
                if _extract_card_cid(card) == norm_key:
                    rec = _card_to_recipient(card, norm_key, "shift_card")
                    if rec is not None:
                        return [rec]
            return [{
                "conversation_id": norm_key,
                "logical_key": norm_key,
                "slot": "",
                "role": "",
                "source": "raw_uuid",
            }]

        # 3. Direct logical key match in directory
        for k, entry in entries.items():
            if k.lower() == low and isinstance(entry, dict):
                rec = _entry_to_recipient(k, entry, "directory")
                if rec is not None:
                    results.append(rec)

        # 4. Special @ addresses
        if low == "@l0":
            for k, entry in entries.items():
                if not isinstance(entry, dict):
                    continue
                if (
                    str(entry.get("level") or "").upper() == "L0"
                    or str(entry.get("role") or "").lower() == "l0"
                ):
                    rec = _entry_to_recipient(k, entry, "directory")
                    if rec is not None:
                        results.append(rec)
            if not results:
                for card in active_cards:
                    if (
                        str(card.get("level") or "").upper() == "L0"
                        or str(card.get("role") or "").lower() == "l0"
                    ):
                        rec = _card_to_recipient(card, "@l0", "shift_card")
                        if rec is not None:
                            results.append(rec)
            return results

        if low in ("@cos", "@role:chief_of_staff", "@role:cos"):
            for k, entry in entries.items():
                if not isinstance(entry, dict):
                    continue
                if k.lower() in ("@cos", "@role:chief_of_staff") or str(entry.get("role") or "").lower() in (
                    "chief_of_staff",
                    "cos",
                ):
                    rec = _entry_to_recipient(k, entry, "directory")
                    if rec is not None:
                        results.append(rec)
            if not results:
                for card in active_cards:
                    if str(card.get("role") or "").lower() in ("chief_of_staff", "cos"):
                        rec = _card_to_recipient(card, "@cos", "shift_card")
                        if rec is not None:
                            results.append(rec)
            return results

        if low == "@parent":
            parent_cid = ""
            if sender_cid:
                for entry in entries.values():
                    if isinstance(entry, dict) and str(entry.get("conversation_id") or "") == sender_cid:
                        parent_cid = str(entry.get("parent_cid") or "").strip()
                        if parent_cid:
                            break
                if not parent_cid:
                    for card in active_cards:
                        if _extract_card_cid(card) == sender_cid:
                            parent_cid = str(
                                card.get("parent_conversation_id") or card.get("parent_cid") or ""
                            ).strip()
                            if parent_cid:
                                break
            if parent_cid:
                resolved_parent_cid = _follow_parent_lineage(parent_cid)
                results.extend(_resolve_inner(resolved_parent_cid, visited))
            if not results:
                results.extend(_resolve_inner("@l0", visited))
            return results

        if low.startswith("@lane:"):
            target_slot = norm_key.split(":", 1)[1].strip()
            for k, entry in entries.items():
                if isinstance(entry, dict) and str(entry.get("slot") or "").strip().lower() == target_slot.lower():
                    rec = _entry_to_recipient(k, entry, "directory")
                    if rec is not None:
                        results.append(rec)
            if not results:
                for card in active_cards:
                    card_slot = str(card.get("slot") or card.get("lane") or "").strip()
                    if card_slot.lower() == target_slot.lower():
                        rec = _card_to_recipient(card, f"@lane:{target_slot}", "shift_card")
                        if rec is not None:
                            results.append(rec)
            return results

        if low.startswith("@role:"):
            target_role = norm_key.split(":", 1)[1].strip().lower()
            for k, entry in entries.items():
                if isinstance(entry, dict) and str(entry.get("role") or "").strip().lower() == target_role:
                    rec = _entry_to_recipient(k, entry, "directory")
                    if rec is not None:
                        results.append(rec)
            for card in active_cards:
                if str(card.get("role") or "").strip().lower() == target_role:
                    rec = _card_to_recipient(card, f"@role:{target_role}", "shift_card")
                    if rec is not None:
                        results.append(rec)
            return results

        if low.startswith("@owner:"):
            target_path = norm_key.split(":", 1)[1].strip()
            for k, entry in entries.items():
                if not isinstance(entry, dict):
                    continue
                globs = entry.get("owned_globs")
                if isinstance(globs, list) and any(_glob_matches(str(g), target_path) for g in globs):
                    rec = _entry_to_recipient(k, entry, "directory")
                    if rec is not None:
                        results.append(rec)
            for card in active_cards:
                globs = _card_owned_globs(card)
                if any(_glob_matches(g, target_path) for g in globs):
                    rec = _card_to_recipient(card, f"@owner:{target_path}", "shift_card")
                    if rec is not None:
                        results.append(rec)
            return results

        return results

    raw_results = _resolve_inner(raw_addr, set())
    deduped: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    for item in raw_results:
        cid = str(item.get("conversation_id") or "").strip()
        if cid and cid not in seen_cids:
            seen_cids.add(cid)
            deduped.append(item)
    _emit_comms_decision_effect(
        action="resolve_address",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/directory.py:resolve_address",
        before="unresolved",
        after=f"resolved:{len(deduped)}",
        receipt_id=f"{raw_addr}:{len(deduped)}",
        effective=bool(deduped),
        ops_dir=ops_dir,
    )
    return deduped


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _extract_record_idem(item: dict[str, Any]) -> str:
    return str(
        item.get("idempotency_key")
        or (item.get("envelope", {}).get("idempotency_key") if isinstance(item.get("envelope"), dict) else "")
        or ""
    ).strip()


def _is_urgent_record(item: dict[str, Any]) -> bool:
    env = item.get("envelope") if isinstance(item.get("envelope"), dict) else item
    prio = str(env.get("priority") or "").strip().lower()
    if prio in ("urgent", "high"):
        return True
    if not prio:
        kind = str(env.get("kind") or "").strip().upper()
        return kind in _URGENT_KINDS
    return False


def spool_to_inbox(
    recipient_key: str,
    envelope: CommsEnvelopeV1 | dict[str, Any],
    *,
    ops_dir: str | Path | None = None,
    reason: str = "offline_or_mid_rotation",
    logical_key: str = "",
) -> dict[str, Any]:
    """Durably spool a redacted envelope to `<ops_dir>/bus_inbox/<safe_recipient>.jsonl`."""
    clean_recipient = redact_secret_text(str(recipient_key).strip(), max_len=240)
    if not clean_recipient:
        raise ValueError("recipient_key must be non-empty")

    env_obj = envelope if isinstance(envelope, CommsEnvelopeV1) else CommsEnvelopeV1.from_dict(envelope)
    env_dict = redact_payload(env_obj.to_dict())
    idem_key = str(env_dict.get("idempotency_key") or "").strip()
    clean_logical = redact_secret_text(str(logical_key).strip(), max_len=240) if logical_key else ""

    inbox_path = _inbox_file(clean_recipient, ops_dir)
    cursor_path = _inbox_cursor_file(clean_recipient, ops_dir)
    inbox_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _inbox_lock_file(clean_recipient, ops_dir)

    dup_result: dict[str, Any] | None = None
    seq = 0
    with _file_lock(lock_path):
        cursor = _normalize_cursor(_read_json_file(cursor_path, default=None), clean_recipient)
        existing = _read_jsonl_records(inbox_path)
        in_acked = bool(idem_key and idem_key in cursor["acked_idempotency_keys"])
        max_existing_seq = 0
        matched_seq: int | None = None

        for item in existing:
            try:
                item_seq = int(item.get("seq") or 0)
            except (TypeError, ValueError):
                item_seq = 0
            if item_seq > max_existing_seq:
                max_existing_seq = item_seq
            existing_idem = _extract_record_idem(item)
            if idem_key and existing_idem == idem_key and matched_seq is None:
                matched_seq = item_seq

        if in_acked or matched_seq is not None:
            dup_result = {
                "spooled": False,
                "duplicate": True,
                "already_acked": bool(in_acked),
                "seq": matched_seq if matched_seq is not None else int(cursor["last_seq"]),
                "recipient_key": clean_recipient,
                "idempotency_key": idem_key,
                "inbox_path": str(inbox_path),
            }
        else:
            seq = max(int(cursor["last_seq"]), max_existing_seq) + 1
            now = _utc_now_iso()
            record: dict[str, Any] = {
                "seq": seq,
                "recipient_key": clean_recipient,
                "idempotency_key": idem_key,
                "reason": redact_secret_text(str(reason), max_len=240),
                "spooled_at_utc": now,
                "envelope": env_dict,
            }
            if clean_logical:
                record["logical_key"] = clean_logical

            line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
            with open(inbox_path, "ab") as fh:
                fh.write(line)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass

            cursor["last_seq"] = seq
            cursor["updated_at_utc"] = now
            _atomic_write_json(cursor_path, cursor)

    if dup_result is not None:
        _emit_comms_decision_effect(
            action="spool_to_inbox",
            consumer_id="fractalpus.comms.router",
            activation_mechanism="fractalpus/comms/directory.py:spool_to_inbox",
            before="not_spooled",
            after="duplicate",
            receipt_id=idem_key or f"{clean_recipient}:{dup_result['seq']}",
            effective=False,
            ops_dir=ops_dir,
        )
        return dup_result

    _emit_comms_decision_effect(
        action="spool_to_inbox",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/directory.py:spool_to_inbox",
        before="not_spooled",
        after=f"spooled:seq:{seq}",
        receipt_id=idem_key or f"{clean_recipient}:{seq}",
        effective=True,
        ops_dir=ops_dir,
    )
    return {
        "spooled": True,
        "duplicate": False,
        "seq": seq,
        "recipient_key": clean_recipient,
        "idempotency_key": idem_key,
        "inbox_path": str(inbox_path),
    }


def _normalize_recipient_keys(recipient_keys: str | list[str]) -> list[str]:
    raw_list = [recipient_keys] if isinstance(recipient_keys, str) else list(recipient_keys)
    result: list[str] = []
    seen: set[str] = set()
    for key in raw_list:
        cleaned = str(key or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def list_inbox(
    recipient_keys: str | list[str],
    *,
    ops_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """List spooled inbox records for one or more recipient keys without draining."""
    keys = _normalize_recipient_keys(recipient_keys)
    records: list[dict[str, Any]] = []
    seen_idem: set[str] = set()
    for key in keys:
        inbox_path = _inbox_file(key, ops_dir)
        for item in _read_jsonl_records(inbox_path):
            idem = str(
                item.get("idempotency_key")
                or (item.get("envelope", {}).get("idempotency_key") if isinstance(item.get("envelope"), dict) else "")
                or ""
            )
            if idem:
                if idem in seen_idem:
                    continue
                seen_idem.add(idem)
            records.append(item)
    return records


def drain_inbox(
    recipient_keys: str | list[str],
    *,
    ops_dir: str | Path | None = None,
    ack: bool = True,
) -> list[dict[str, Any]]:
    """Atomically claim and drain spooled inbox records for `recipient_keys`."""
    keys = _normalize_recipient_keys(recipient_keys)
    drained: list[dict[str, Any]] = []
    seen_idem: set[str] = set()
    all_drained_idems: list[str] = []

    for key in keys:
        inbox_path = _inbox_file(key, ops_dir)
        cursor_path = _inbox_cursor_file(key, ops_dir)
        lock_path = _inbox_lock_file(key, ops_dir)
        if not inbox_path.is_file():
            continue
        with _file_lock(lock_path):
            cursor = _normalize_cursor(_read_json_file(cursor_path, default=None), key)
            acked_set = set(cursor["acked_idempotency_keys"])
            items = _read_jsonl_records(inbox_path)
            max_seq = int(cursor["last_seq"])
            max_acked_seq = int(cursor["last_acked_seq"])
            newly_acked: list[str] = []

            for item in items:
                try:
                    item_seq = int(item.get("seq") or 0)
                except (TypeError, ValueError):
                    item_seq = 0
                if item_seq > max_seq:
                    max_seq = item_seq
                idem = _extract_record_idem(item)
                if idem:
                    if idem in acked_set or idem in seen_idem:
                        continue
                    seen_idem.add(idem)
                    newly_acked.append(idem)
                    all_drained_idems.append(idem)
                if item_seq > max_acked_seq:
                    max_acked_seq = item_seq
                drained.append(item)

            if ack:
                for idem in newly_acked:
                    if idem not in acked_set:
                        acked_set.add(idem)
                        cursor["acked_idempotency_keys"].append(idem)
                cursor["last_seq"] = max(int(cursor["last_seq"]), max_seq)
                cursor["last_acked_seq"] = max(int(cursor["last_acked_seq"]), max_acked_seq)
                cursor["updated_at_utc"] = _utc_now_iso()
                _atomic_write_json(cursor_path, cursor)
                if inbox_path.is_file():
                    try:
                        inbox_path.unlink()
                    except OSError:
                        # Fallback to truncation if unlink fails on Windows
                        with open(inbox_path, "wb") as fh:
                            fh.truncate(0)

    if ack and len(keys) > 1 and all_drained_idems:
        _merge_acked_keys_into_cursor(keys[0], all_drained_idems, ops_dir=ops_dir)

    _emit_comms_decision_effect(
        action="drain_inbox",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/directory.py:drain_inbox",
        before="spooled",
        after=f"drained:{len(drained)}",
        receipt_id=f"drain:{len(drained)}",
        effective=bool(drained),
        ops_dir=ops_dir,
    )
    return drained


def drain_urgent_inbox(
    recipient_keys: str | list[str],
    *,
    ops_dir: str | Path | None = None,
    ack: bool = True,
) -> list[dict[str, Any]]:
    """Atomically drain ONLY URGENT/HIGH envelopes, leaving NORMAL/DIGEST records intact on disk."""
    keys = _normalize_recipient_keys(recipient_keys)
    drained: list[dict[str, Any]] = []
    seen_idem: set[str] = set()
    all_drained_idems: list[str] = []

    for key in keys:
        inbox_path = _inbox_file(key, ops_dir)
        cursor_path = _inbox_cursor_file(key, ops_dir)
        lock_path = _inbox_lock_file(key, ops_dir)
        if not inbox_path.is_file():
            continue
        with _file_lock(lock_path):
            cursor = _normalize_cursor(_read_json_file(cursor_path, default=None), key)
            acked_set = set(cursor["acked_idempotency_keys"])
            items = _read_jsonl_records(inbox_path)
            remaining: list[dict[str, Any]] = []
            max_seq = int(cursor["last_seq"])
            max_acked_seq = int(cursor["last_acked_seq"])
            newly_acked: list[str] = []

            for item in items:
                try:
                    item_seq = int(item.get("seq") or 0)
                except (TypeError, ValueError):
                    item_seq = 0
                if item_seq > max_seq:
                    max_seq = item_seq
                idem = _extract_record_idem(item)
                if _is_urgent_record(item):
                    if idem:
                        if idem in acked_set or idem in seen_idem:
                            continue
                        seen_idem.add(idem)
                        newly_acked.append(idem)
                        all_drained_idems.append(idem)
                    if item_seq > max_acked_seq:
                        max_acked_seq = item_seq
                    drained.append(item)
                else:
                    remaining.append(item)

            if ack:
                for idem in newly_acked:
                    if idem not in acked_set:
                        acked_set.add(idem)
                        cursor["acked_idempotency_keys"].append(idem)
                cursor["last_seq"] = max(int(cursor["last_seq"]), max_seq)
                cursor["last_acked_seq"] = max(int(cursor["last_acked_seq"]), max_acked_seq)
                cursor["updated_at_utc"] = _utc_now_iso()
                _atomic_write_json(cursor_path, cursor)
                if remaining:
                    content = "".join(
                        json.dumps(rec, ensure_ascii=False) + "\n" for rec in remaining
                    )
                    _atomic_write_text(inbox_path, content)
                elif inbox_path.is_file():
                    try:
                        inbox_path.unlink()
                    except OSError:
                        with open(inbox_path, "wb") as fh:
                            fh.truncate(0)

    if ack and len(keys) > 1 and all_drained_idems:
        _merge_acked_keys_into_cursor(keys[0], all_drained_idems, ops_dir=ops_dir)

    _emit_comms_decision_effect(
        action="drain_urgent_inbox",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/directory.py:drain_urgent_inbox",
        before="spooled",
        after=f"drained_urgent:{len(drained)}",
        receipt_id=f"drain_urgent:{len(drained)}",
        effective=bool(drained),
        ops_dir=ops_dir,
    )
    return drained


def _render_fallback_envelope_text(env_data: dict[str, Any]) -> str:
    """Render a redacted fallback push text for unknown-kind or legacy envelopes."""
    priority_str = redact_secret_text(str(env_data.get("priority") or "NORMAL").strip().upper(), max_len=32) or "NORMAL"
    kind_str = redact_secret_text(str(env_data.get("kind") or "UNKNOWN").strip().upper(), max_len=64) or "UNKNOWN"
    to_str = redact_secret_text(str(env_data.get("to") or env_data.get("recipient_cid") or "unknown").strip(), max_len=120) or "unknown"
    sender_parts = [
        redact_secret_text(str(p).strip(), max_len=120)
        for p in (
            env_data.get("sender_role") or env_data.get("from"),
            env_data.get("sender_slot"),
            env_data.get("sender_cid"),
        )
        if isinstance(p, str) and p.strip()
    ]
    sender_str = "/".join(sender_parts) if sender_parts else "unknown"
    env_id = redact_secret_text(
        str(env_data.get("envelope_id") or env_data.get("id") or env_data.get("idempotency_key") or "unknown").strip(),
        max_len=120,
    ) or "unknown"
    lines = [f"[COMMS:{priority_str}:{kind_str}] to={to_str} from={sender_str} id={env_id}"]
    subject = env_data.get("subject")
    if isinstance(subject, str) and subject.strip():
        lines.append(redact_secret_text(subject.strip(), max_len=240))
    raw_msg = env_data.get("message")
    if not isinstance(raw_msg, str) or not raw_msg.strip():
        raw_msg = env_data.get("body")
    if isinstance(raw_msg, str) and raw_msg.strip():
        lines.append(redact_secret_text(raw_msg.strip(), max_len=2000))
    payload = env_data.get("payload")
    if isinstance(payload, dict) and payload:
        compact_payload = json.dumps(
            redact_payload(payload),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
        if len(compact_payload) > 400:
            compact_payload = compact_payload[:397] + "..."
        lines.append(f"payload={compact_payload}")
    return "\n".join(lines)


def drain_inbox_for_session_start(
    cid: str,
    *,
    role: str = "",
    slot: str = "",
    level: str = "",
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Drain all inbox queues applicable to a starting session and render a push summary."""
    clean_cid = str(cid or "").strip()
    keys: list[str] = []
    if clean_cid:
        keys.append(clean_cid)

    lineage_keys: list[str] = []
    directory = load_directory(ops_dir)
    entries = directory.get("entries", {})
    if clean_cid and isinstance(entries, dict):
        for role_key, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            if str(entry.get("conversation_id") or "").strip() == clean_cid:
                if role_key and role_key.strip():
                    keys.append(role_key.strip())
                    lineage_keys.append(role_key.strip())
                for prev in entry.get("previous_cids") or []:
                    prev_str = str(prev or "").strip()
                    if prev_str:
                        keys.append(prev_str)
                        lineage_keys.append(prev_str)
                entry_level = str(entry.get("level") or "").strip()
                entry_role = str(entry.get("role") or "").strip()
                entry_slot = str(entry.get("slot") or "").strip()
                if entry_level.upper() == "L0":
                    keys.append("@l0")
                    lineage_keys.append("@l0")
                if entry_role.lower() in ("chief_of_staff", "cos"):
                    keys.append("@cos")
                    lineage_keys.append("@cos")
                if entry_role:
                    keys.append(f"@role:{entry_role}")
                    lineage_keys.append(f"@role:{entry_role}")
                if entry_slot:
                    keys.append(f"@lane:{entry_slot}")
                    lineage_keys.append(f"@lane:{entry_slot}")

    if level and level.strip().upper() == "L0":
        keys.append("@l0")
        lineage_keys.append("@l0")
    if role and role.strip().lower() in ("chief_of_staff", "cos"):
        keys.append("@cos")
        lineage_keys.append("@cos")
    if role and role.strip():
        keys.append(f"@role:{role.strip()}")
        lineage_keys.append(f"@role:{role.strip()}")
    if slot and slot.strip():
        keys.append(f"@lane:{slot.strip()}")
        lineage_keys.append(f"@lane:{slot.strip()}")

    recipient_keys = _normalize_recipient_keys(keys)

    # Merge acked_idempotency_keys from previous_cids & logical role keys into cid's cursor before draining
    if clean_cid and lineage_keys:
        inherited_acked: list[str] = []
        for lk in _normalize_recipient_keys(lineage_keys):
            if lk == clean_cid:
                continue
            src_cursor = get_inbox_cursor(lk, ops_dir=ops_dir)
            inherited_acked.extend(src_cursor["acked_idempotency_keys"])
        if inherited_acked:
            _merge_acked_keys_into_cursor(clean_cid, inherited_acked, ops_dir=ops_dir)

    records = drain_inbox(recipient_keys, ops_dir=ops_dir, ack=True)

    envelopes: list[dict[str, Any]] = []
    rendered_parts: list[str] = []
    for rec in records:
        env_data = rec.get("envelope") if isinstance(rec.get("envelope"), dict) else rec
        try:
            env = CommsEnvelopeV1.from_dict(env_data)
            envelopes.append(env.to_dict())
            rendered_parts.append(env.render_push_text())
        except ValueError:
            envelopes.append(redact_payload(env_data))
            rendered_parts.append(_render_fallback_envelope_text(env_data))

    rendered_summary = "\n---\n".join(rendered_parts)
    _emit_comms_decision_effect(
        action="drain_inbox_for_session_start",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/directory.py:drain_inbox_for_session_start",
        before="session_start_pending",
        after=f"drained:{len(envelopes)}",
        receipt_id=f"session_start:{clean_cid}:{len(envelopes)}",
        effective=bool(envelopes),
        ops_dir=ops_dir,
    )
    return {
        "drained_count": len(envelopes),
        "envelopes": envelopes,
        "rendered_summary": rendered_summary,
        "recipient_keys": recipient_keys,
    }
