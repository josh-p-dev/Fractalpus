"""Comms v2 logical directory, address resolution, and durable inbox spooling.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fnmatch
import json
import os
from pathlib import Path
import re
import tempfile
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
    "resolve_comms_ops_dir",
    "load_directory",
    "register_entry",
    "unregister_entry",
    "subscribe_topic",
    "unsubscribe_topic",
    "rebind_logical_role",
    "discover_shift_cards",
    "resolve_address",
    "spool_to_inbox",
    "list_inbox",
    "drain_inbox",
    "drain_inbox_for_session_start",
]

_DIRECTORY_FILENAME = "bus_directory.json"
_INBOX_DIRNAME = "bus_inbox"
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
_DEFAULT_TOPIC_SUBSCRIBERS: dict[str, list[str]] = {
    "#pr-ready": ["@cos"],
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _find_repo_root(start: str | Path | None = None) -> Path:
    if _hook_find_repo_root is not None:
        return _hook_find_repo_root(start)
    origin = Path(start).resolve() if start is not None else Path(__file__).resolve().parent
    if origin.is_file():
        origin = origin.parent
    for candidate in (origin, *origin.parents):
        if (
            (candidate / ".ops").exists()
            or (candidate / ".git").exists()
            or (candidate / "fractalpus.config.json").is_file()
        ):
            return candidate
    return origin


def _resolve_ops_dir(repo_root: str | Path | None = None) -> Path:
    if _hook_resolve_ops_dir is not None:
        return _hook_resolve_ops_dir(repo_root)
    env_val = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_val:
        return Path(env_val).expanduser()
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


@contextmanager
def _file_lock(lock_path: Path, timeout_s: float = 0.5) -> Iterator[None]:
    if _hook_file_lock is not None:
        with _hook_file_lock(lock_path, timeout_s=timeout_s):
            yield
        return

    target = Path(lock_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout_s))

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


def _append_jsonl_locked(path: Path, record: dict[str, Any], lock_timeout_s: float = 0.5) -> None:
    if _hook_append_jsonl_locked is not None:
        _hook_append_jsonl_locked(path, record, lock_timeout_s=lock_timeout_s)
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.parent / f".{target.name}.lock"
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    with _file_lock(lock_path, timeout_s=lock_timeout_s):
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
    p = _directory_path(ops_dir)
    return p.parent / f".{p.name}.lock"


def _inbox_dir(ops_dir: str | Path | None = None) -> Path:
    return resolve_comms_ops_dir(ops_dir) / _INBOX_DIRNAME


def _inbox_file(recipient_key: str, ops_dir: str | Path | None = None) -> Path:
    return _inbox_dir(ops_dir) / f"{_safe_cid(recipient_key)}.jsonl"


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
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Register or update a logical directory entry and optional topic subscriptions."""
    clean_key = redact_secret_text(str(role_key).strip(), max_len=240)
    clean_cid = redact_secret_text(str(conversation_id).strip(), max_len=240)
    if not clean_key:
        raise ValueError("role_key must be non-empty")
    if not clean_cid:
        raise ValueError("conversation_id must be non-empty")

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
        if isinstance(existing, dict):
            prev = existing.get("previous_cids")
            if isinstance(prev, list):
                previous_cids = [str(c) for c in prev if c]
            old_cid = str(existing.get("conversation_id") or "")
            if old_cid and old_cid != clean_cid and old_cid not in previous_cids:
                previous_cids.append(old_cid)

        now = _utc_now_iso()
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
            "updated_at_utc": now,
        }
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
    with _file_lock(_directory_lock_path(ops_dir)):
        directory = load_directory(ops_dir)
        subs = directory["topics"].get(norm_topic)
        if isinstance(subs, list):
            subs = [s for s in subs if s != clean_sub]
            directory["topics"][norm_topic] = subs
            directory["updated_at_utc"] = _utc_now_iso()
            _atomic_write_json(dir_path, directory)
        else:
            subs = []
    return {"topic": norm_topic, "subscribers": list(subs)}


def rebind_logical_role(
    role_key: str,
    new_cid: str,
    *,
    old_cid: str | None = None,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Atomically rebind `role_key` to `new_cid`, preserving existing metadata."""
    clean_key = redact_secret_text(str(role_key).strip(), max_len=240)
    clean_new_cid = redact_secret_text(str(new_cid).strip(), max_len=240)
    if not clean_key:
        raise ValueError("role_key must be non-empty")
    if not clean_new_cid:
        raise ValueError("new_cid must be non-empty")

    dir_path = _directory_path(ops_dir)
    with _file_lock(_directory_lock_path(ops_dir)):
        directory = load_directory(ops_dir)
        existing = directory["entries"].get(clean_key)
        now = _utc_now_iso()

        if isinstance(existing, dict):
            entry = dict(existing)
            previous_cids = [str(c) for c in entry.get("previous_cids", []) if c]
            prior = str(entry.get("conversation_id") or "")
            for candidate in (prior, old_cid or ""):
                c = redact_secret_text(str(candidate).strip(), max_len=240) if candidate else ""
                if c and c != clean_new_cid and c not in previous_cids:
                    previous_cids.append(c)
            entry["role_key"] = clean_key
            entry["conversation_id"] = clean_new_cid
            entry["previous_cids"] = previous_cids
            entry["rebound_at_utc"] = now
            entry["updated_at_utc"] = now
        else:
            previous_cids = []
            if old_cid:
                c = redact_secret_text(str(old_cid).strip(), max_len=240)
                if c and c != clean_new_cid:
                    previous_cids.append(c)
            entry = {
                "role_key": clean_key,
                "conversation_id": clean_new_cid,
                "slot": "",
                "role": "",
                "level": "",
                "parent_cid": "",
                "owned_globs": [],
                "topics": [],
                "previous_cids": previous_cids,
                "rebound_at_utc": now,
                "updated_at_utc": now,
            }

        directory["entries"][clean_key] = entry
        directory["updated_at_utc"] = now
        _atomic_write_json(dir_path, directory)
    return entry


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
) -> list[dict[str, Any]]:
    """Discover valid shift card JSON files across standard and extra shifts directories."""
    resolved_ops = resolve_comms_ops_dir(ops_dir)
    if ops_dir is not None and str(ops_dir).strip():
        candidate_dirs: list[Path] = [resolved_ops / "shifts"]
    else:
        repo_root = _find_repo_root()
        candidate_dirs = [
            resolved_ops / "shifts",
            repo_root / ".ops" / "shifts",
            Path("D:/Fractalpus-ops/shifts"),
        ]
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
    return {
        "conversation_id": cid,
        "logical_key": logical_key,
        "slot": str(entry.get("slot") or ""),
        "role": str(entry.get("role") or ""),
        "source": source,
    }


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
            # Enrich from directory or shift cards if known
            for k, entry in entries.items():
                if isinstance(entry, dict) and str(entry.get("conversation_id") or "") == norm_key:
                    rec = _entry_to_recipient(k, entry, "directory")
                    if rec is not None:
                        return [rec]
            for card in cards:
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
            for card in cards:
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
            for card in cards:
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
                    for card in cards:
                        if _extract_card_cid(card) == sender_cid:
                            parent_cid = str(
                                card.get("parent_conversation_id") or card.get("parent_cid") or ""
                            ).strip()
                            if parent_cid:
                                break
            if parent_cid:
                results.extend(_resolve_inner(parent_cid, visited))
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
            for card in cards:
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
            for card in cards:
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
            for card in cards:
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
    return deduped


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    for line in text.splitlines():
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


def spool_to_inbox(
    recipient_key: str,
    envelope: CommsEnvelopeV1 | dict[str, Any],
    *,
    ops_dir: str | Path | None = None,
    reason: str = "offline_or_mid_rotation",
) -> dict[str, Any]:
    """Durably spool a redacted envelope to `<ops_dir>/bus_inbox/<safe_recipient>.jsonl`."""
    clean_recipient = redact_secret_text(str(recipient_key).strip(), max_len=240)
    if not clean_recipient:
        raise ValueError("recipient_key must be non-empty")

    env_obj = envelope if isinstance(envelope, CommsEnvelopeV1) else CommsEnvelopeV1.from_dict(envelope)
    env_dict = redact_payload(env_obj.to_dict())
    idem_key = str(env_dict.get("idempotency_key") or "")

    inbox_path = _inbox_file(clean_recipient, ops_dir)
    inbox_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = inbox_path.parent / f".{inbox_path.name}.lock"

    record = {
        "recipient_key": clean_recipient,
        "idempotency_key": idem_key,
        "reason": redact_secret_text(str(reason), max_len=240),
        "spooled_at_utc": _utc_now_iso(),
        "envelope": env_dict,
    }

    with _file_lock(lock_path):
        existing = _read_jsonl_records(inbox_path)
        for item in existing:
            existing_idem = str(
                item.get("idempotency_key")
                or (item.get("envelope", {}).get("idempotency_key") if isinstance(item.get("envelope"), dict) else "")
                or ""
            )
            if idem_key and existing_idem == idem_key:
                return {
                    "spooled": False,
                    "duplicate": True,
                    "recipient_key": clean_recipient,
                    "idempotency_key": idem_key,
                    "inbox_path": str(inbox_path),
                }
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        with open(inbox_path, "ab") as fh:
            fh.write(line)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass

    return {
        "spooled": True,
        "duplicate": False,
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

    for key in keys:
        inbox_path = _inbox_file(key, ops_dir)
        lock_path = inbox_path.parent / f".{inbox_path.name}.lock"
        if not inbox_path.is_file():
            continue
        with _file_lock(lock_path):
            items = _read_jsonl_records(inbox_path)
            if ack and inbox_path.is_file():
                try:
                    inbox_path.unlink()
                except OSError:
                    # Fallback to truncation if unlink fails on Windows
                    with open(inbox_path, "wb") as fh:
                        fh.truncate(0)
            for item in items:
                idem = str(
                    item.get("idempotency_key")
                    or (
                        item.get("envelope", {}).get("idempotency_key")
                        if isinstance(item.get("envelope"), dict)
                        else ""
                    )
                    or ""
                )
                if idem:
                    if idem in seen_idem:
                        continue
                    seen_idem.add(idem)
                drained.append(item)
    return drained


def drain_inbox_for_session_start(
    cid: str,
    *,
    role: str = "",
    slot: str = "",
    level: str = "",
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Drain all inbox queues applicable to a starting session and render a push summary."""
    keys: list[str] = []
    if cid and cid.strip():
        keys.append(cid.strip())
    if level and level.strip().upper() == "L0":
        keys.append("@l0")
    if role and role.strip().lower() in ("chief_of_staff", "cos"):
        keys.append("@cos")
    if role and role.strip():
        keys.append(f"@role:{role.strip()}")
    if slot and slot.strip():
        keys.append(f"@lane:{slot.strip()}")

    recipient_keys = _normalize_recipient_keys(keys)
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
            envelopes.append(env_data)

    rendered_summary = "\n---\n".join(rendered_parts)
    return {
        "drained_count": len(envelopes),
        "envelopes": envelopes,
        "rendered_summary": rendered_summary,
        "recipient_keys": recipient_keys,
    }
