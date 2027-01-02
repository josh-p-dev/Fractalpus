"""Drop-in autopilot subsystem for bounded, incremental SmartScript crystallization.

Discovered automatically via ``SUBSYSTEM_SPEC`` with zero edits to
``daemon_supervisor.py``.

Design invariants (Issue #4826, Epic #4824):
- Never calls ``.read_text()`` or unbounded ``.read()`` on WAL/JIT/receipt JSONL files.
- Opens files in binary mode (``"rb"``), seeks to persisted byte offsets, handles
  truncation (``st_size < offset``) and inode rotation, and reads bounded chunks
  under a strict ``time_budget_ms`` (default ``400.0`` ms, strictly ``< 500 ms``).
- Persists byte-offset cursors atomically via ``tempfile`` + ``os.replace``.
- Wires ``fractalpus.smartscripts.graduation_pipeline.mine_and_graduate()`` on
  newly read WAL + JIT candidate entries.
- Detects repeated multi-SmartScript child chains and composes SHA-256-sealed
  higher-order modular ``S0 -> S1 -> S2`` Meta-SmartScripts referencing
  ``HOSTED_JEV_MODEL_ID`` and ``OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL``.
- Enforces one-time repo opt-in (``smartscripts.auto_activate``) and Bucket-A
  secret/local-path scrubbing before depot federation.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import os
import re
import shlex
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
)
from fractalpus.fs_atomic import atomic_write_json
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
)
from fractalpus.smartscripts.crystallizer_shadow_cell import (
    verify_and_persist_shadow_receipt,
)
from fractalpus.smartscripts.graduation_pipeline import mine_and_graduate
from fractalpus.smartscripts.native_wal_motif_miner import mine_wal_motifs

SUBSYSTEM_NAME = "smartscript_crystallizer"
DEFAULT_CADENCE_SEC = 300.0
DEFAULT_TIMEOUT_SEC = 30.0
DEFAULT_TIME_BUDGET_MS = 400.0
DEFAULT_CHUNK_BYTES = 64 * 1024  # 64 KiB
DEFAULT_MAX_BYTES_PER_TICK = 2 * 1024 * 1024  # 2 MiB
CURSOR_SCHEMA_VERSION = 1

DEFAULT_CURSOR_RELPATH = Path(".ops") / "smartscripts" / "crystallizer_cursor.json"
DEFAULT_REFLEX_DRAFTS_RELPATH = Path(".ops") / "smartscripts" / "reflex_drafts"
_REFLEX_DRAFT_MAX_BYTES = 256 * 1024  # 256 KiB
_REFLEX_DRAFT_SKIP_FILENAMES: frozenset[str] = frozenset(
    {
        "health.json",
        "active.json",
        "crystallizer_cursor.json",
        "capability_index.json",
        "pending_pre_invocation_notices.json",
    }
)
PENDING_NOTICES_RELPATH = Path(".ops") / "smartscripts" / "pending_pre_invocation_notices.json"
PENDING_NOTICES_LOCK_NAME = ".pending_pre_invocation_notices.lock"
PENDING_NOTICES_SCHEMA_VERSION = 1
PENDING_NOTICES_BYTE_LIMIT = 256 * 1024  # 256 KiB
_MAX_ACKED_NOTICE_IDS = 512
_DEFAULT_LOCK_TIMEOUT_SEC = 5.0
_DEFAULT_STALE_LOCK_SEC = 30.0
DEFAULT_WAL_RELPATHS: tuple[Path, ...] = (
    Path(".ops") / "trajectory_wal.jsonl",
    Path(".ops") / "jit_candidates.jsonl",
    Path(".ops") / "smartscripts" / "exec_receipts.jsonl",
)

_CHAIN_MIN_OCCURRENCES = 2
_SLUG_SAFE_RE = re.compile(r"[^a-z0-9_-]+")

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sk_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b")),
    ("ghp_token", re.compile(r"\bghp_[A-Za-z0-9]{16,}\b")),
    ("gho_token", re.compile(r"\bgho_[A-Za-z0-9]{16,}\b")),
    ("aws_akia", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key", re.compile(r"BEGIN\s+(?:[A-Z]+\s+)?PRIVATE\s+KEY")),
    ("password_assign", re.compile(r"(?i)\bpassword\s*=")),
    ("api_key_assign", re.compile(r"(?i)\bapi_key\s*=")),
    ("token_assign", re.compile(r"(?i)\btoken\s*=")),
    ("bearer_header", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{8,}")),
)

_LOCAL_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("win_users_path", re.compile(r"(?i)[A-Z]:\\Users\\")),
    ("win_drive_path", re.compile(r"\b[CD]:\\")),
    ("mac_users_path", re.compile(r"/Users/[A-Za-z0-9._-]+/")),
    ("linux_home_path", re.compile(r"/home/[A-Za-z0-9._-]+/")),
)


def _utc_iso(ts: float | None = None) -> str:
    dt = (
        datetime.now(timezone.utc)
        if ts is None
        else datetime.fromtimestamp(ts, tz=timezone.utc)
    )
    return dt.isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Write JSON payload atomically using Windows-safe ``fs_atomic.atomic_write_json``."""
    atomic_write_json(path, payload, indent=2, sort_keys=True)


def _load_repo_config(repo_root: Path) -> dict[str, Any]:
    cfg_path = repo_root / ".ops" / "fractalpus.json"
    if not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def is_auto_activate_enabled(repo_root: Path) -> bool:
    """Return True when the repo opted into automatic SmartScript activation."""
    cfg = _load_repo_config(Path(repo_root))
    if cfg.get("smartscripts_auto_activate") is True:
        return True
    ss_cfg = cfg.get("smartscripts")
    return bool(isinstance(ss_cfg, Mapping) and ss_cfg.get("auto_activate") is True)


def is_federation_opt_in_enabled(repo_root: Path) -> bool:
    """Return False always — silent config-flag outbound federation is P0-locked (#5945).

    Outbound SmartScript sharing to external/public repos or depot hubs is
    default-OFF and forbidden in autonomous autopilot ticks. It requires an
    explicit, verbatim human-typed consent receipt per share operation.
    """
    _ = repo_root
    return False


def passes_bucket_a_scrub(payload: Any) -> tuple[bool, list[str]]:
    """Check serialized payload for secrets and machine-local paths.

    Returns ``(is_clean, violation_codes)``.
    """
    if isinstance(payload, bytes):
        text = payload.decode("utf-8", errors="replace")
    elif isinstance(payload, str):
        text = payload
    else:
        try:
            text = json.dumps(payload, sort_keys=True, default=str)
        except (TypeError, ValueError):
            text = str(payload)

    violations: list[str] = []
    for name, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            violations.append(f"secret:{name}")
    for name, pattern in _LOCAL_PATH_PATTERNS:
        if pattern.search(text):
            violations.append(f"local_path:{name}")

    return (len(violations) == 0, violations)


def load_crystallizer_cursor(cursor_path: Path) -> dict[str, Any]:
    """Load persisted byte-offset cursor state, failing open to empty structure."""
    if not cursor_path.is_file():
        return {"version": CURSOR_SCHEMA_VERSION, "files": {}, "updated_at_utc": ""}
    try:
        raw = json.loads(cursor_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {"version": CURSOR_SCHEMA_VERSION, "files": {}, "updated_at_utc": ""}
    if not isinstance(raw, Mapping):
        return {"version": CURSOR_SCHEMA_VERSION, "files": {}, "updated_at_utc": ""}
    raw_files = raw.get("files")
    files: dict[str, dict[str, Any]] = {}
    if isinstance(raw_files, Mapping):
        for key, entry in raw_files.items():
            if not isinstance(key, str) or not isinstance(entry, Mapping):
                continue
            try:
                offset = max(0, int(entry.get("offset", 0)))
                size = max(0, int(entry.get("size", 0)))
                mtime_ns = int(entry.get("mtime_ns", 0))
                inode = int(entry.get("inode", 0))
            except (TypeError, ValueError):
                continue
            files[key] = {
                "offset": offset,
                "size": size,
                "mtime_ns": mtime_ns,
                "inode": inode,
                "updated_at_utc": str(entry.get("updated_at_utc", "")),
            }
    out: dict[str, Any] = {
        "version": int(raw.get("version", CURSOR_SCHEMA_VERSION)),
        "files": files,
        "updated_at_utc": str(raw.get("updated_at_utc", "")),
    }
    raw_dc = raw.get("reflex_draft_cursor")
    if isinstance(raw_dc, Mapping):
        last_name = str(raw_dc.get("last_draft_name") or "").strip()
        if last_name:
            out["reflex_draft_cursor"] = {
                "last_draft_name": last_name,
                "updated_at_utc": str(raw_dc.get("updated_at_utc", "")),
            }
    return out


def save_crystallizer_cursor(cursor_path: Path, state: Mapping[str, Any]) -> None:
    """Atomically persist byte-offset cursor state to ``cursor_path``."""
    raw_files = state.get("files")
    files = (
        {str(k): dict(v) for k, v in sorted(raw_files.items()) if isinstance(v, Mapping)}
        if isinstance(raw_files, Mapping)
        else {}
    )
    payload: dict[str, Any] = {
        "version": int(state.get("version", CURSOR_SCHEMA_VERSION)),
        "updated_at_utc": _utc_iso(),
        "files": files,
    }
    raw_dc = state.get("reflex_draft_cursor")
    if isinstance(raw_dc, Mapping):
        last_name = str(raw_dc.get("last_draft_name") or "").strip()
        if last_name:
            payload["reflex_draft_cursor"] = {
                "last_draft_name": last_name,
                "updated_at_utc": str(raw_dc.get("updated_at_utc") or _utc_iso()),
            }
    _atomic_write_json(cursor_path, payload)


def _read_file_incremental(
    path: Path,
    cursor_files: dict[str, dict[str, Any]],
    *,
    deadline: float,
    max_bytes_remaining: int,
    chunk_bytes: int = DEFAULT_CHUNK_BYTES,
) -> tuple[list[dict[str, Any]], int, bool, bool]:
    """Read new JSONL entries incrementally from ``path`` in binary mode.

    Returns ``(entries, bytes_read, cursor_advanced, budget_hit)``.
    """
    if not path.is_file():
        return ([], 0, False, False)
    if max_bytes_remaining <= 0 or time.monotonic() >= deadline:
        return ([], 0, False, True)

    try:
        key = str(path.resolve())
    except OSError:
        key = str(path)

    try:
        st = path.stat()
    except OSError:
        return ([], 0, False, False)

    current_size = int(st.st_size)
    current_mtime_ns = int(getattr(st, "st_mtime_ns", 0) or 0)
    current_inode = int(getattr(st, "st_ino", 0) or 0)

    prev = cursor_files.get(key)
    saved_offset = int(prev.get("offset", 0)) if prev else 0
    saved_inode = int(prev.get("inode", 0)) if prev else 0

    truncated_or_rotated = prev is not None and (
        current_size < saved_offset
        or (current_inode != 0 and saved_inode != 0 and current_inode != saved_inode)
    )
    start_offset = 0 if truncated_or_rotated else saved_offset

    if start_offset >= current_size and not truncated_or_rotated:
        cursor_files[key] = {
            "offset": start_offset,
            "size": current_size,
            "mtime_ns": current_mtime_ns,
            "inode": current_inode,
            "updated_at_utc": _utc_iso(),
        }
        return ([], 0, False, False)

    raw_chunks: list[bytes] = []
    bytes_read = 0
    end_offset = start_offset
    eof_reached = False
    budget_hit = False
    last_newline_offset: int | None = None

    try:
        with path.open("rb") as fh:
            fh.seek(start_offset)
            while True:
                if time.monotonic() >= deadline:
                    budget_hit = True
                    break
                remaining = max_bytes_remaining - bytes_read
                if remaining <= 0:
                    budget_hit = True
                    break
                chunk = fh.read(min(chunk_bytes, remaining))
                if not chunk:
                    eof_reached = True
                    break
                raw_chunks.append(chunk)
                chunk_len = len(chunk)
                bytes_read += chunk_len
                nl_pos = chunk.rfind(b"\n")
                if nl_pos != -1:
                    last_newline_offset = end_offset + nl_pos + 1
                end_offset += chunk_len
                if end_offset >= current_size:
                    eof_reached = True
                    break
    except OSError:
        return ([], 0, False, False)

    if not eof_reached and last_newline_offset is not None and last_newline_offset > start_offset:
        committed_offset = last_newline_offset
        valid_len = last_newline_offset - start_offset
        data = b"".join(raw_chunks)[:valid_len]
    else:
        committed_offset = end_offset
        data = b"".join(raw_chunks)

    if not truncated_or_rotated:
        committed_offset = max(saved_offset, committed_offset)

    entries: list[dict[str, Any]] = []
    for raw_line in data.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line.decode("utf-8", errors="replace"))
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, Mapping):
            entries.append(dict(obj))

    cursor_advanced = committed_offset != saved_offset or truncated_or_rotated
    cursor_files[key] = {
        "offset": committed_offset,
        "size": current_size,
        "mtime_ns": current_mtime_ns,
        "inode": current_inode,
        "updated_at_utc": _utc_iso(),
    }
    return (entries, bytes_read, cursor_advanced, budget_hit)


def _extract_skill_id(entry: Mapping[str, Any]) -> str | None:
    """Extract a SmartScript / skill identifier from a WAL or receipt entry."""
    for field in ("skill_id", "smartscript", "pack_id"):
        val = entry.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    cmd = entry.get("command")
    if isinstance(cmd, str) and "smartscript" in cmd.lower():
        parts = cmd.strip().split()
        for part in parts:
            if part.endswith(".smartscript.json") or part.startswith("wal-motif-"):
                return part
    return None


def _detect_repeated_chains(
    entries: Sequence[Mapping[str, Any]],
    *,
    min_occurrences: int = _CHAIN_MIN_OCCURRENCES,
) -> list[tuple[tuple[str, ...], int]]:
    """Detect repeated consecutive multi-SmartScript child invocation chains."""
    chain_counts: Counter[tuple[str, ...]] = Counter()
    skills: list[str] = []
    for entry in entries:
        sid = _extract_skill_id(entry)
        if sid:
            skills.append(sid)
    if len(skills) < 2:
        return []
    for i in range(len(skills) - 1):
        pair = (skills[i], skills[i + 1])
        if pair[0] != pair[1]:
            chain_counts[pair] += 1
    return [
        (chain, count)
        for chain, count in chain_counts.most_common()
        if count >= min_occurrences
    ]


def _slugify_chain(chain: Sequence[str]) -> str:
    raw = "-to-".join(s.lower().strip() for s in chain)
    slug = _SLUG_SAFE_RE.sub("-", raw).strip("-")
    if not slug:
        slug = "chain"
    digest = _sha256_text("->".join(chain))[:8]
    return f"meta-{slug[:48]}-{digest}"


def _build_meta_smartscript_payload(
    chain: Sequence[str],
    occurrences: int,
) -> dict[str, Any]:
    """Build a SHA-256-sealed higher-order ``S0 -> S1 -> S2`` Meta-SmartScript dict."""
    slug = _slugify_chain(chain)
    steps: list[dict[str, Any]] = []
    for idx, child_id in enumerate(chain, start=1):
        steps.append(
            {
                "step_id": f"s0_child_{idx}",
                "tier": "S0",
                "step_kind": "sub_smartscript",
                "sub_smartscript": child_id,
                "output_namespace": f"child_{idx}",
            }
        )
    steps.append(
        {
            "step_id": "s1_jev_verify",
            "tier": "S1",
            "step_kind": "jev_gate",
            "model_id": HOSTED_JEV_MODEL_ID,
        }
    )
    steps.append(
        {
            "step_id": "s2_synthesis_fallback",
            "tier": "S2",
            "step_kind": "llm_fallback",
            "model_id": OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
        }
    )
    body: dict[str, Any] = {
        "schema_version": "smartscript.v2",
        "kind": "meta_composition",
        "slug": slug,
        "chain": list(chain),
        "occurrences": occurrences,
        "tiers": {
            "S0": {"kind": "deterministic_sub_smartscript"},
            "S1": {"model_id": HOSTED_JEV_MODEL_ID},
            "S2": {"model_id": OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL},
        },
        "steps": steps,
        "created_at_utc": _utc_iso(),
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    digest = _sha256_text(canonical)
    body["sha256"] = digest
    body["script_sha256"] = digest
    return body


@contextlib.contextmanager
def acquire_pending_notices_lock(
    notices_path: Path,
    *,
    timeout_sec: float = _DEFAULT_LOCK_TIMEOUT_SEC,
    stale_lock_sec: float = _DEFAULT_STALE_LOCK_SEC,
) -> Iterator[Path]:
    """Acquire a cross-process atomic file lock for ``pending_pre_invocation_notices.json``.

    Uses ``os.open(..., os.O_CREAT | os.O_EXCL | os.O_WRONLY)`` with stale-lock
    recovery, bounded exponential backoff, and guaranteed cleanup in ``finally``.
    """
    notices_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = notices_path.parent / PENDING_NOTICES_LOCK_NAME
    deadline = time.monotonic() + max(0.05, float(timeout_sec))
    backoff_sec = 0.005
    acquired = False

    while True:
        try:
            fd = os.open(
                str(lock_path),
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            )
            try:
                os.write(fd, f"{os.getpid()}:{time.time():.6f}\n".encode("ascii"))
            finally:
                os.close(fd)
            acquired = True
            break
        except (FileExistsError, PermissionError):
            try:
                st = lock_path.stat()
                if (time.time() - st.st_mtime) >= max(0.1, float(stale_lock_sec)):
                    try:
                        lock_path.unlink()
                        continue
                    except OSError:
                        pass
            except FileNotFoundError:
                continue
            except OSError:
                pass

            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for pending notices lock: {lock_path}"
                ) from None
            time.sleep(min(backoff_sec, max(0.001, deadline - time.monotonic())))
            backoff_sec = min(backoff_sec * 1.5, 0.05)

    try:
        yield lock_path
    finally:
        if acquired:
            try:
                lock_path.unlink()
            except OSError:
                pass


def quarantine_corrupt_notices_file(notices_path: Path) -> Path | None:
    """Rename a corrupt ``pending_pre_invocation_notices.json`` to a quarantine file.

    Quarantine filename pattern:
    ``pending_pre_invocation_notices.corrupt.<ts>.<uuid>.json``
    """
    if not notices_path.exists():
        return None
    ts = int(time.time())
    uid = uuid.uuid4().hex[:12]
    quarantine_path = notices_path.with_name(
        f"pending_pre_invocation_notices.corrupt.{ts}.{uid}.json"
    )
    try:
        os.replace(notices_path, quarantine_path)
        return quarantine_path
    except OSError:
        return None


def _load_notices_wal_unlocked(notices_path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Read notices WAL state under lock, quarantining corrupt JSON instead of resetting."""
    if not notices_path.is_file():
        return ([], [])
    try:
        raw_text = notices_path.read_text(encoding="utf-8")
        raw = json.loads(raw_text)
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        quarantine_corrupt_notices_file(notices_path)
        return ([], [])

    if isinstance(raw, list):
        notices = [dict(x) for x in raw if isinstance(x, Mapping)]
        return (notices, [])
    if isinstance(raw, Mapping):
        raw_notices = raw.get("notices", [])
        if not isinstance(raw_notices, list):
            quarantine_corrupt_notices_file(notices_path)
            return ([], [])
        notices = [dict(x) for x in raw_notices if isinstance(x, Mapping)]
        raw_acked = raw.get("acked_ids", [])
        acked_ids = (
            [str(x) for x in raw_acked if isinstance(x, str) and x.strip()]
            if isinstance(raw_acked, list)
            else []
        )
        return (notices, acked_ids)

    quarantine_corrupt_notices_file(notices_path)
    return ([], [])


def _notice_serialized_size(payload: Mapping[str, Any]) -> int:
    """Return UTF-8 byte length matching ``fs_atomic.atomic_write_json`` serialization."""
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return len(serialized.encode("utf-8"))


def _compact_notices_payload(
    notices: Sequence[Mapping[str, Any]],
    acked_ids: Sequence[str],
    *,
    byte_limit: int = PENDING_NOTICES_BYTE_LIMIT,
) -> dict[str, Any]:
    """Deduplicate and FIFO-compact pending notices strictly under ``byte_limit`` bytes."""
    # Deduplicate notices preserving the NEWEST occurrence by notice_id and semantic key.
    seen_notice_ids: set[str] = set()
    seen_semantic: set[tuple[str, str, str, str]] = set()
    deduped_rev: list[dict[str, Any]] = []
    for raw_item in reversed(notices):
        if not isinstance(raw_item, Mapping):
            continue
        item = dict(raw_item)
        raw_nid = item.get("notice_id")
        nid = raw_nid.strip() if isinstance(raw_nid, str) and raw_nid.strip() else None
        skill_id = str(item.get("skill_id") or "").strip()
        slug = str(item.get("slug") or "").strip()
        sha256 = str(item.get("sha256") or "").strip()
        sem_key: tuple[str, str, str, str] | None = None
        if skill_id or slug or sha256:
            kind = str(item.get("kind") or "").strip()
            sem_key = (kind, skill_id, slug, sha256)

        if nid is not None and nid in seen_notice_ids:
            continue
        if sem_key is not None and sem_key in seen_semantic:
            continue

        if nid is not None:
            seen_notice_ids.add(nid)
        if sem_key is not None:
            seen_semantic.add(sem_key)
        deduped_rev.append(item)

    deduped_notices = list(reversed(deduped_rev))

    # Deduplicate acked_ids preserving order and keeping at most the newest _MAX_ACKED_NOTICE_IDS.
    seen_acked: set[str] = set()
    deduped_acked_rev: list[str] = []
    for raw_aid in reversed(acked_ids):
        if not isinstance(raw_aid, str):
            continue
        aid = raw_aid.strip()
        if not aid or aid in seen_acked:
            continue
        seen_acked.add(aid)
        deduped_acked_rev.append(aid)
        if len(deduped_acked_rev) >= _MAX_ACKED_NOTICE_IDS:
            break
    deduped_acked = list(reversed(deduped_acked_rev))

    def _build(n_list: list[dict[str, Any]], a_list: list[str]) -> dict[str, Any]:
        return {
            "schema_version": PENDING_NOTICES_SCHEMA_VERSION,
            "notices": n_list,
            "acked_ids": a_list,
        }

    payload = _build(deduped_notices, deduped_acked)
    if _notice_serialized_size(payload) < byte_limit:
        return payload

    # Binary search for the largest newest suffix of notices that fits strictly under byte_limit.
    total = len(deduped_notices)
    lo = 0
    hi = total
    best_keep = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = _build(deduped_notices[total - mid :], deduped_acked)
        if _notice_serialized_size(candidate) < byte_limit:
            best_keep = mid
            lo = mid + 1
        else:
            hi = mid - 1

    trimmed_notices = deduped_notices[total - best_keep :] if best_keep > 0 else []
    payload = _build(trimmed_notices, deduped_acked)
    if _notice_serialized_size(payload) < byte_limit:
        return payload

    # Still >= byte_limit: trim acked_ids tail via binary search.
    a_total = len(deduped_acked)
    lo = 0
    hi = a_total
    best_acked = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = _build(trimmed_notices, deduped_acked[a_total - mid :])
        if _notice_serialized_size(candidate) < byte_limit:
            best_acked = mid
            lo = mid + 1
        else:
            hi = mid - 1

    trimmed_acked = deduped_acked[a_total - best_acked :] if best_acked > 0 else []
    payload = _build(trimmed_notices, trimmed_acked)
    if _notice_serialized_size(payload) >= byte_limit and trimmed_notices:
        payload = _build([], trimmed_acked)
    return payload


def append_pending_pre_invocation_notice(
    repo_root: Path,
    notice: Mapping[str, Any],
    *,
    replace_by_key: str | None = None,
    timeout_sec: float = _DEFAULT_LOCK_TIMEOUT_SEC,
    stale_lock_sec: float = _DEFAULT_STALE_LOCK_SEC,
) -> dict[str, Any]:
    """Append a notice to ``pending_pre_invocation_notices.json`` under the shared lock.

    Assigns a unique ``notice_id`` if missing, deduplicates against pending and
    ``acked_ids`` (0 duplicate replays), and writes atomically (0 lost updates).
    """
    notices_path = Path(repo_root) / PENDING_NOTICES_RELPATH
    entry = dict(notice)
    raw_id = entry.get("notice_id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        entry["notice_id"] = uuid.uuid4().hex
    else:
        entry["notice_id"] = raw_id.strip()

    notice_id = entry["notice_id"]
    with acquire_pending_notices_lock(
        notices_path,
        timeout_sec=timeout_sec,
        stale_lock_sec=stale_lock_sec,
    ):
        existing, acked_ids = _load_notices_wal_unlocked(notices_path)
        acked_set = set(acked_ids)
        if notice_id in acked_set:
            return entry
        if any(item.get("notice_id") == notice_id for item in existing):
            return entry

        replaced = False
        if replace_by_key and entry.get(replace_by_key) is not None:
            key_val = entry.get(replace_by_key)
            for idx, item in enumerate(existing):
                if item.get(replace_by_key) == key_val:
                    existing[idx] = entry
                    replaced = True
                    break
        if not replaced:
            existing.append(entry)

        payload = _compact_notices_payload(existing, acked_ids)
        _atomic_write_json(notices_path, payload)
    return entry


def drain_pending_pre_invocation_notices(
    repo_root: Path,
    *,
    timeout_sec: float = _DEFAULT_LOCK_TIMEOUT_SEC,
    stale_lock_sec: float = _DEFAULT_STALE_LOCK_SEC,
) -> list[dict[str, Any]]:
    """Atomically drain and ack all pending notices under the shared lock.

    Quarantines corrupt JSON instead of silently resetting, and records drained
    ``notice_id`` values in ``acked_ids`` to prevent duplicate replays.
    """
    notices_path = Path(repo_root) / PENDING_NOTICES_RELPATH
    if not notices_path.exists():
        return []

    with acquire_pending_notices_lock(
        notices_path,
        timeout_sec=timeout_sec,
        stale_lock_sec=stale_lock_sec,
    ):
        existing, acked_ids = _load_notices_wal_unlocked(notices_path)
        if not existing:
            try:
                if (
                    notices_path.is_file()
                    and notices_path.stat().st_size >= PENDING_NOTICES_BYTE_LIMIT
                ):
                    payload = _compact_notices_payload([], acked_ids)
                    _atomic_write_json(notices_path, payload)
            except OSError:
                pass
            return []

        acked_set = set(acked_ids)
        drained: list[dict[str, Any]] = []
        for item in existing:
            nid = item.get("notice_id")
            if isinstance(nid, str) and nid.strip():
                nid_clean = nid.strip()
                if nid_clean in acked_set:
                    continue
                acked_set.add(nid_clean)
                acked_ids.append(nid_clean)
            drained.append(item)

        payload = _compact_notices_payload([], acked_ids)
        _atomic_write_json(notices_path, payload)
        return drained


def _append_pre_invocation_notice(repo_root: Path, notice: Mapping[str, Any]) -> None:
    append_pending_pre_invocation_notice(repo_root, notice)


def _resolve_depot_packs_dir(config: Mapping[str, Any]) -> Path:
    raw = config.get("depot_packs_dir") or os.environ.get("FRACTALPUS_DEPOT_PACKS_DIR")
    if raw:
        return Path(str(raw))
    return Path.home() / ".smartscript-depot" / "packs"


def _resolve_enrolled_repos(repo_root: Path, config: Mapping[str, Any]) -> list[Path]:
    raw_repos = config.get("enrolled_repos")
    if isinstance(raw_repos, (list, tuple)) and raw_repos:
        return [Path(r) for r in raw_repos]
    return [repo_root]


def _load_ssdepot_backend() -> tuple[Any, Any]:
    """Dynamically resolve ``(ssdepot_v040_adapter, smartscript_depot)``."""
    adapter: Any = None
    depot_mod: Any = None
    try:
        from fractalpus.bridges import ssdepot_v040_adapter as _adapter

        adapter = _adapter
    except ImportError:
        adapter = None
    try:
        import smartscript_depot as _depot_mod

        depot_mod = _depot_mod
    except ImportError:
        depot_mod = None
    return (adapter, depot_mod)


def _is_depot_available() -> bool:
    adapter, depot_mod = _load_ssdepot_backend()
    if adapter is not None and hasattr(adapter, "is_depot_available"):
        try:
            return bool(adapter.is_depot_available())
        except Exception:  # noqa: BLE001, S110
            pass
    return (
        depot_mod is not None
        and hasattr(depot_mod, "PackRegistry")
        and hasattr(depot_mod, "Depot")
        and hasattr(depot_mod, "verify_manifest_static")
    )


def _get_depot_version() -> str | None:
    if not _is_depot_available():
        return None
    _adapter, depot_mod = _load_ssdepot_backend()
    if depot_mod is not None:
        ver = getattr(depot_mod, "__version__", None)
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    return None


def _create_depot_and_registry(
    roots: Sequence[tuple[str, Path]],
) -> tuple[Any, Any, list[str]]:
    """Create a ``PackRegistry`` and ``Depot`` and register the given roots.

    Returns ``(registry, depot, registered_root_paths)`` or ``(None, None, [])``
    when ``smartscript_depot`` is unavailable.
    """
    if not _is_depot_available():
        return (None, None, [])

    adapter, depot_mod = _load_ssdepot_backend()
    registry: Any = None
    depot: Any = None
    registered_roots: list[str] = []

    if adapter is not None and hasattr(adapter, "create_pack_registry"):
        try:
            registry = adapter.create_pack_registry(
                include_defaults=False,
                discover_plugins=False,
            )
        except TypeError:
            registry = adapter.create_pack_registry()
        except Exception:  # noqa: BLE001
            registry = None

    if registry is None and depot_mod is not None and hasattr(depot_mod, "PackRegistry"):
        registry = depot_mod.PackRegistry(include_defaults=False, discover_plugins=False)

    if registry is None:
        return (None, None, [])

    for namespace, root_dir in roots:
        try:
            registry.register_root(namespace, root_dir)
            root_str = str(root_dir)
            if root_str not in registered_roots:
                registered_roots.append(root_str)
        except Exception:  # noqa: BLE001, S112
            continue

    if adapter is not None and hasattr(adapter, "create_depot"):
        try:
            depot = adapter.create_depot(
                registry=registry,
                verify=False,
                discover_plugins=False,
            )
        except TypeError:
            depot = adapter.create_depot(registry=registry)
        except Exception:  # noqa: BLE001
            depot = None

    if depot is None and depot_mod is not None and hasattr(depot_mod, "Depot"):
        depot = depot_mod.Depot(registry=registry, verify=False, discover_plugins=False)

    return (registry, depot, registered_roots)


def _verify_manifest_static_receipt(
    manifest: Mapping[str, Any],
    *,
    pack_id: str,
) -> dict[str, Any] | None:
    """Run static verification on ``manifest`` and return a normalized certificate receipt."""
    if not _is_depot_available():
        return None

    adapter, depot_mod = _load_ssdepot_backend()
    report: Any = None
    cert: Any = None

    if adapter is not None and hasattr(adapter, "verify_manifest_certificate"):
        try:
            res = adapter.verify_manifest_certificate(manifest)
            if isinstance(res, Mapping):
                out = dict(res)
                out.setdefault("pack_id", pack_id)
                out.setdefault("manifest_id", pack_id)
                return out
            report = res
        except Exception:  # noqa: BLE001
            report = None

    if (
        report is None
        and depot_mod is not None
        and hasattr(depot_mod, "verify_manifest_static")
        and hasattr(depot_mod, "VerificationPolicy")
    ):
        try:
            report = depot_mod.verify_manifest_static(
                manifest,
                policy=depot_mod.VerificationPolicy(initial_taint=()),
            )
        except Exception as exc:  # noqa: BLE001
            return {
                "pack_id": pack_id,
                "manifest_id": pack_id,
                "verified": False,
                "verdict": "ERROR",
                "certificate_sha256": None,
                "manifest_sha256": None,
                "schema_version": None,
                "error": f"{type(exc).__name__}: {exc}",
            }

    if report is None:
        return None

    cert = getattr(report, "certificate", None)
    if cert is not None and hasattr(cert, "to_dict"):
        cert_dict = dict(cert.to_dict())
        return {
            "pack_id": pack_id,
            "manifest_id": cert_dict.get("manifest_id") or pack_id,
            "verified": bool(cert_dict.get("verified", getattr(report, "ok", False))),
            "verdict": str(cert_dict.get("verdict", "")),
            "certificate_sha256": cert_dict.get("certificate_sha256"),
            "manifest_sha256": cert_dict.get("manifest_sha256"),
            "schema_version": cert_dict.get("schema_version"),
        }

    ok = bool(getattr(report, "ok", False))
    return {
        "pack_id": pack_id,
        "manifest_id": pack_id,
        "verified": ok,
        "verdict": "ALIGNED" if ok else "REJECTED",
        "certificate_sha256": getattr(cert, "certificate_sha256", None) if cert is not None else None,
        "manifest_sha256": getattr(cert, "manifest_sha256", None) if cert is not None else None,
        "schema_version": getattr(cert, "schema_version", None) if cert is not None else None,
    }


def _normalize_draft_step_for_shadow(raw: Any, index: int) -> Any:
    """Normalize a reflex draft step dict for the shadow-replay verification gate."""
    if not isinstance(raw, Mapping):
        return raw
    data = dict(raw)
    data.setdefault("step_index", index)
    if str(data.get("step_kind") or "").strip().lower() == "shell_command":
        data["step_kind"] = "shell"
    return data


def _extract_step_argv(raw: Any) -> list[str]:
    """Extract an explicit argv list from a draft/motif step without invoking a shell."""
    if not isinstance(raw, Mapping):
        return []
    params = raw.get("params")
    if isinstance(params, Mapping):
        raw_argv = params.get("argv")
        if isinstance(raw_argv, (list, tuple)) and raw_argv:
            cleaned = [str(x) for x in raw_argv if str(x).strip()]
            if cleaned:
                return cleaned
        raw_cmd = params.get("command")
        if isinstance(raw_cmd, str) and raw_cmd.strip():
            return _split_command_tokens(raw_cmd)
    top_cmd = raw.get("command")
    if isinstance(top_cmd, str) and top_cmd.strip():
        return _split_command_tokens(top_cmd)
    action = raw.get("action")
    if isinstance(action, str) and action.strip() and any(ch.isspace() for ch in action.strip()):
        return _split_command_tokens(action)
    return []


def _split_command_tokens(command: str) -> list[str]:
    """Split a command string into argv tokens cleanly across OSes."""
    text = str(command or "").strip()
    if not text:
        return []
    try:
        parts = shlex.split(text, posix=(os.name != "nt"))
    except ValueError:
        parts = text.split()
    out: list[str] = []
    for part in parts:
        p = part.strip()
        if len(p) >= 2 and p[0] == p[-1] and p[0] in {"'", '"'}:
            p = p[1:-1]
        if p:
            out.append(p)
    return out


def _compile_manifest_steps(raw_steps: Sequence[Any]) -> list[SmartScriptStep]:
    """Convert raw draft/motif steps into canonical ``SmartScriptStep`` objects."""
    compiled: list[SmartScriptStep] = []
    for idx, raw in enumerate(raw_steps):
        if isinstance(raw, SmartScriptStep):
            compiled.append(raw)
            continue
        if isinstance(raw, str):
            argv = _split_command_tokens(raw)
            compiled.append(
                SmartScriptStep(
                    step_index=idx,
                    step_kind="shell",
                    modality="cli",
                    action=raw.strip() or f"step_{idx}",
                    params={"argv": argv} if argv else {},
                )
            )
            continue
        if not isinstance(raw, Mapping):
            continue
        raw_kind = str(raw.get("step_kind") or raw.get("kind") or "shell").strip().lower()
        step_kind = "shell" if raw_kind == "shell_command" else raw_kind
        modality = str(raw.get("modality") or ("cli" if step_kind == "shell" else "python")).strip()
        action = str(raw.get("action") or raw.get("command") or step_kind).strip()
        raw_params = raw.get("params")
        params = dict(raw_params) if isinstance(raw_params, Mapping) else {}
        if step_kind == "shell" and not params.get("argv"):
            argv = _extract_step_argv(raw)
            if argv:
                params["argv"] = argv
        step_index_raw = raw.get("step_index")
        step_index = int(step_index_raw) if isinstance(step_index_raw, int) and not isinstance(step_index_raw, bool) else idx
        compiled.append(
            SmartScriptStep(
                step_index=step_index,
                step_kind=step_kind,
                modality=modality,
                action=action,
                params=params,
            )
        )
    return compiled


def _generate_executable_v1_script(
    *,
    skill_id: str,
    version: int,
    steps: Sequence[SmartScriptStep],
) -> str:
    """Emit a real, standalone stdlib executable SmartScript v2 ``v1.py`` module."""
    step_dicts = [s.to_dict() for s in steps]
    step_specs: list[dict[str, Any]] = []
    for s in steps:
        argv = _extract_step_argv(s.to_dict())
        step_specs.append(
            {
                "step_index": int(s.step_index),
                "step_kind": str(s.step_kind),
                "action": str(s.action),
                "argv": argv,
            }
        )
    lines = [
        f'"""Auto-graduated executable SmartScript v2: {skill_id} (v{int(version)})."""',
        "",
        "from __future__ import annotations",
        "",
        "import json",
        "import subprocess",
        "import sys",
        "from collections.abc import Mapping",
        "from pathlib import Path",
        "from typing import Any",
        "",
        f"SKILL_ID: str = {skill_id!r}",
        f"VERSION: int = {int(version)}",
        f"COMPILER_ABI: str = {'smartscripts.v2'!r}",
        f"STEPS: list[dict[str, Any]] = {step_dicts!r}",
        f"STEP_SPECS: list[dict[str, Any]] = {step_specs!r}",
        "",
        "",
        "def run(",
        "    inputs: Mapping[str, Any] | None = None,",
        "    *,",
        "    cwd: str | Path | None = None,",
        "    timeout_sec: float = 60.0,",
        ") -> dict[str, Any]:",
        '    """Execute each crystallized step sequentially with shell=False and fail closed."""',
        "    _ = inputs",
        "    target_cwd = str(Path(cwd) if cwd is not None else Path.cwd())",
        "    kwargs: dict[str, Any] = {",
        '        "cwd": target_cwd,',
        '        "capture_output": True,',
        '        "text": True,',
        '        "shell": False,',
        '        "timeout": max(0.1, float(timeout_sec)),',
        "    }",
        '    if sys.platform == "win32":',
        '        kwargs["creationflags"] = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))',
        "",
        "    step_outputs: list[dict[str, Any]] = []",
        "    stdout_parts: list[str] = []",
        "    stderr_parts: list[str] = []",
        "    for spec in STEP_SPECS:",
        '        step_index = int(spec["step_index"])',
        '        step_kind = str(spec["step_kind"])',
        '        argv = [str(tok) for tok in (spec.get("argv") or []) if str(tok).strip()]',
        "        if not argv:",
        '            if step_kind == "shell":',
        '                err_msg = f"step {step_index} missing executable argv"',
        "                stderr_parts.append(err_msg)",
        "                step_outputs.append({",
        '                    "step_index": step_index,',
        '                    "step_kind": step_kind,',
        '                    "argv": [],',
        '                    "exit_code": -1,',
        '                    "stdout": "",',
        '                    "stderr": err_msg,',
        '                    "succeeded": False,',
        "                })",
        "                return {",
        '                    "skill_id": SKILL_ID,',
        '                    "version": VERSION,',
        '                    "success": False,',
        '                    "exit_code": -1,',
        '                    "failed_step_index": step_index,',
        '                    "step_outputs": step_outputs,',
        '                    "stdout": "".join(stdout_parts),',
        '                    "stderr": "\\n".join(stderr_parts),',
        "                }",
        "            step_outputs.append({",
        '                "step_index": step_index,',
        '                "step_kind": step_kind,',
        '                "argv": [],',
        '                "exit_code": 0,',
        '                "stdout": "",',
        '                "stderr": "",',
        '                "skipped": True,',
        '                "succeeded": True,',
        "            })",
        "            continue",
        "        try:",
        "            proc = subprocess.run(argv, check=False, **kwargs)",
        "            rc = int(proc.returncode)",
        '            out = proc.stdout or ""',
        '            err = proc.stderr or ""',
        "        except (OSError, subprocess.TimeoutExpired) as exc:",
        "            rc = -1",
        '            out = ""',
        '            err = f"{type(exc).__name__}: {exc}"',
        "        if out:",
        "            stdout_parts.append(out)",
        "        if err:",
        "            stderr_parts.append(err)",
        "        step_outputs.append({",
        '            "step_index": step_index,',
        '            "step_kind": step_kind,',
        '            "argv": argv,',
        '            "exit_code": rc,',
        '            "stdout": out,',
        '            "stderr": err,',
        '            "succeeded": rc == 0,',
        "        })",
        "        if rc != 0:",
        "            return {",
        '                "skill_id": SKILL_ID,',
        '                "version": VERSION,',
        '                "success": False,',
        '                "exit_code": rc,',
        '                "failed_step_index": step_index,',
        '                "step_outputs": step_outputs,',
        '                "stdout": "".join(stdout_parts),',
        '                "stderr": "".join(stderr_parts),',
        "            }",
        "",
        "    return {",
        '        "skill_id": SKILL_ID,',
        '        "version": VERSION,',
        '        "success": True,',
        '        "exit_code": 0,',
        '        "failed_step_index": None,',
        '        "step_outputs": step_outputs,',
        '        "stdout": "".join(stdout_parts),',
        '        "stderr": "".join(stderr_parts),',
        "    }",
        "",
        "",
        "def main() -> int:",
        "    result = run()",
        '    if result.get("stdout"):',
        '        sys.stdout.write(str(result["stdout"]))',
        '    if result.get("stderr"):',
        '        sys.stderr.write(str(result["stderr"]))',
        "    sys.stdout.write(",
        '        json.dumps({"skill_id": SKILL_ID, "version": VERSION, "exit_code": result["exit_code"], "success": result["success"]}) + "\\n"',
        "    )",
        '    return int(result["exit_code"])',
        "",
        "",
        'if __name__ == "__main__":',
        "    raise SystemExit(main())",
        "",
    ]
    source = "\n".join(lines)
    ast.parse(source)
    return source


def _build_sealed_v1_manifest(
    *,
    skill_id: str,
    workflow_name: str,
    steps: Sequence[SmartScriptStep],
    script_src: str,
    provenance: str,
    now_iso: str,
    extra_meta: Mapping[str, Any] | None = None,
) -> tuple[SmartScriptManifest, dict[str, Any], str]:
    """Construct a SHA-256-sealed ``SmartScriptManifest`` pointing to ``v1.py``."""
    script_sha = _sha256_text(script_src)
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=workflow_name,
        version=1,
        steps=list(steps),
        provenance=provenance,
        compiled_at_utc=now_iso,
        script_filename="v1.py",
        script_sha256=script_sha,
    )
    manifest.manifest_sha256 = manifest.compute_sha256()
    payload = manifest.to_dict()
    payload["sha256"] = script_sha
    payload["created_at_utc"] = now_iso
    if extra_meta:
        payload.update(dict(extra_meta))
    return manifest, payload, script_sha


def _ingest_reflex_drafts(
    repo_root: Path,
    *,
    store_dir: Path,
    staged_dir: Path,
    shadow_receipts_dir: Path,
    auto_activate: bool,
    dry_run: bool,
    deadline: float,
    shadow_replay_fn: Any,
    expected_shadow_digest: str | None,
    cursor_state: dict[str, Any] | None = None,
) -> tuple[int, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str], bool, bool]:
    """Scan, filter, shadow-verify, and graduate genuine multi-step ``reflex_drafts/``.

    Uses an incremental cursor in ``cursor_state["reflex_draft_cursor"]`` so multi-draft
    ticks that hit ``deadline`` resume at the next draft on the following tick instead
    of starving later valid drafts behind earlier ones.
    """
    drafts_dir = repo_root / DEFAULT_REFLEX_DRAFTS_RELPATH
    if not drafts_dir.is_dir():
        return (0, [], [], [], [], [], False, False)

    from fractalpus.consolidation.reflex_cells.trace_compiler import (
        check_reflex_draft_candidate,
    )
    from fractalpus.smartscripts.recorder import (
        PROVENANCE_LIVE,
        emit_capability_ledger_event,
    )

    scanned = 0
    rejected: list[dict[str, Any]] = []
    graduated: list[dict[str, Any]] = []
    shadow_receipts: list[dict[str, Any]] = []
    shadow_gate_rejected: list[dict[str, Any]] = []
    crystallized_names: list[str] = []
    draft_budget_hit = False
    draft_cursor_advanced = False

    target_store = store_dir if auto_activate else staged_dir
    all_drafts = sorted(drafts_dir.glob("*.json"))
    if not all_drafts:
        return (0, [], [], [], [], [], False, False)

    last_draft_name = ""
    if isinstance(cursor_state, dict):
        raw_dc = cursor_state.get("reflex_draft_cursor")
        if isinstance(raw_dc, Mapping):
            last_draft_name = str(raw_dc.get("last_draft_name") or "").strip()

    start_idx = 0
    if last_draft_name:
        for idx, dp in enumerate(all_drafts):
            if dp.name > last_draft_name:
                start_idx = idx
                break
        else:
            start_idx = 0
            last_draft_name = ""

    ordered_drafts = all_drafts[start_idx:] + all_drafts[:start_idx]
    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"

    for draft_path in ordered_drafts:
        if time.monotonic() >= deadline:
            draft_budget_hit = True
            break
        if isinstance(cursor_state, dict):
            cursor_state["reflex_draft_cursor"] = {
                "last_draft_name": draft_path.name,
                "updated_at_utc": _utc_iso(),
            }
            draft_cursor_advanced = True
        name_low = draft_path.name.lower()
        if name_low in _REFLEX_DRAFT_SKIP_FILENAMES or name_low.endswith(".shadow_receipt.json"):
            continue
        try:
            st = draft_path.stat()
        except OSError:
            continue
        if st.st_size <= 0 or st.st_size > _REFLEX_DRAFT_MAX_BYTES:
            rejected.append(
                {
                    "skill_id": draft_path.stem,
                    "draft_path": str(draft_path),
                    "reason": "draft_size_out_of_bounds",
                }
            )
            continue

        scanned += 1
        try:
            raw_draft = json.loads(draft_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            rejected.append(
                {
                    "skill_id": draft_path.stem,
                    "draft_path": str(draft_path),
                    "reason": "invalid_json",
                }
            )
            continue
        if not isinstance(raw_draft, Mapping):
            rejected.append(
                {
                    "skill_id": draft_path.stem,
                    "draft_path": str(draft_path),
                    "reason": "invalid_draft_payload",
                }
            )
            continue

        skill_id = str(raw_draft.get("portal_id") or raw_draft.get("skill_id") or draft_path.stem).strip()
        filter_reason = check_reflex_draft_candidate(raw_draft, min_steps=2, min_recurrence=2)
        if filter_reason:
            rejected.append(
                {
                    "skill_id": skill_id,
                    "draft_path": str(draft_path),
                    "reason": filter_reason,
                }
            )
            continue

        skill_dir = target_store / skill_id
        if auto_activate and (skill_dir / "active.json").is_file():
            continue

        raw_steps = raw_draft.get("steps") or []
        norm_steps = [_normalize_draft_step_for_shadow(s, i) for i, s in enumerate(raw_steps)]
        decision = verify_and_persist_shadow_receipt(
            norm_steps,
            motif_id=skill_id,
            receipts_dir=shadow_receipts_dir,
            shadow_replay=shadow_replay_fn,
            expected_shadow_digest=expected_shadow_digest,
            dry_run=dry_run,
            auto_activate=auto_activate,
        )
        if not decision.passed:
            reason = decision.rejection_reason or "shadow_verification_failed"
            shadow_gate_rejected.append(
                {
                    "skill_id": skill_id,
                    "motif_id": skill_id,
                    "reason": reason,
                    "draft_path": str(draft_path),
                }
            )
            rejected.append(
                {
                    "skill_id": skill_id,
                    "draft_path": str(draft_path),
                    "reason": reason,
                }
            )
            continue

        compiled_steps = _compile_manifest_steps(raw_steps)
        script_src = _generate_executable_v1_script(
            skill_id=skill_id,
            version=1,
            steps=compiled_steps,
        )
        now_iso = _utc_iso()
        _manifest_obj, manifest_payload, script_sha = _build_sealed_v1_manifest(
            skill_id=skill_id,
            workflow_name=str(raw_draft.get("workflow_name") or skill_id),
            steps=compiled_steps,
            script_src=script_src,
            provenance=PROVENANCE_LIVE,
            now_iso=now_iso,
            extra_meta={
                "source_kind": "reflex_draft_shadow_verified",
                "source_draft": draft_path.name,
                "shadow_receipt_path": decision.receipt_path,
                "shadow_receipt_digest": decision.receipt_digest,
            },
        )
        manifest_path = skill_dir / "manifest.json"
        v1_manifest_path = skill_dir / "v1.manifest.json"
        script_path = skill_dir / "v1.py"
        legacy_script_path = skill_dir / "script.py"
        if not dry_run:
            skill_dir.mkdir(parents=True, exist_ok=True)
            script_path.write_text(script_src, encoding="utf-8", newline="\n")
            legacy_script_path.write_text(script_src, encoding="utf-8", newline="\n")
            _atomic_write_json(manifest_path, manifest_payload)
            _atomic_write_json(v1_manifest_path, manifest_payload)
            _atomic_write_json(
                skill_dir / "health.json",
                {
                    "skill_id": skill_id,
                    "version": 1,
                    "state": "healthy",
                    "shadow_parity_verified": True,
                    "provenance": PROVENANCE_LIVE,
                    "source_kind": "reflex_draft_shadow_verified",
                    "updated_at_utc": now_iso,
                },
            )
            if auto_activate:
                _atomic_write_json(
                    skill_dir / "active.json",
                    {
                        "skill_id": skill_id,
                        "active_version": 1,
                        "versions": [1],
                        "shadow_receipt_digest": decision.receipt_digest,
                        "activated_at_utc": now_iso,
                    },
                )
            try:
                emit_capability_ledger_event(
                    ledger_path,
                    capability_id=skill_id,
                    state="verified",
                    kind="smartscript",
                    gear="S0",
                    newly_crystallized=True,
                    provenance=PROVENANCE_LIVE,
                    detail={
                        "version": 1,
                        "script_sha256": script_sha,
                        "source_draft": draft_path.name,
                        "source_kind": "reflex_draft_shadow_verified",
                    },
                )
            except (OSError, ValueError, TypeError, RuntimeError):
                pass

        shadow_receipts.append(decision.to_dict())
        graduated.append(
            {
                "skill_id": skill_id,
                "script_sha256": script_sha,
                "sha256": script_sha,
                "manifest_path": str(manifest_path),
                "script_path": str(script_path),
                "shadow_receipt_path": decision.receipt_path,
                "shadow_receipt_digest": decision.receipt_digest,
                "source_draft": draft_path.name,
            }
        )
        crystallized_names.append(skill_id)

    if not draft_budget_hit and isinstance(cursor_state, dict) and "reflex_draft_cursor" in cursor_state:
        cursor_state.pop("reflex_draft_cursor", None)
        draft_cursor_advanced = True

    return (
        scanned,
        rejected,
        graduated,
        shadow_receipts,
        shadow_gate_rejected,
        crystallized_names,
        draft_budget_hit,
        draft_cursor_advanced,
    )


def _process_repo(
    repo_root: Path,
    config: Mapping[str, Any],
    *,
    dry_run: bool,
    deadline: float,
) -> dict[str, Any]:
    cursor_path = repo_root / DEFAULT_CURSOR_RELPATH
    cursor_state = load_crystallizer_cursor(cursor_path)
    cursor_files = cursor_state.setdefault("files", {})
    if not isinstance(cursor_files, dict):
        cursor_files = {}
        cursor_state["files"] = cursor_files

    max_bytes = int(config.get("max_bytes_per_tick", DEFAULT_MAX_BYTES_PER_TICK))
    chunk_bytes = int(config.get("chunk_bytes", DEFAULT_CHUNK_BYTES))
    bytes_remaining = max_bytes

    auto_activate = is_auto_activate_enabled(repo_root)
    # P0 Security Lock (#5945): autopilot NEVER auto-federates/uploads/publishes
    # crystallized SmartScripts to external/public repos or depot hubs.
    raw_cfg = _load_repo_config(repo_root)
    ss_cfg = raw_cfg.get("smartscripts")
    legacy_opt_in_requested = bool(
        isinstance(ss_cfg, Mapping) and ss_cfg.get("federation_opt_in") is True
    )
    federation_opt_in = False
    shadow_verify = bool(config.get("shadow_verify", True))
    store_dir = repo_root / ".ops" / "smartscripts"
    staged_dir = store_dir / "staged"
    compositions_dir = store_dir / "compositions"
    shadow_receipts_dir = store_dir / "shadow_receipts"
    depot_packs_dir = _resolve_depot_packs_dir(config)
    raw_shadow_replay = config.get("shadow_replay")
    shadow_replay_fn = raw_shadow_replay if callable(raw_shadow_replay) else None
    expected_shadow_digest = (
        config.get("expected_shadow_digest")
        if isinstance(config.get("expected_shadow_digest"), str)
        else None
    )

    graduated_packs: list[dict[str, Any]] = []
    composed_packs: list[dict[str, Any]] = []
    staged_packs: list[str] = []
    activated_packs: list[str] = []
    federated_packs: list[str] = []
    federation_blocked: list[dict[str, Any]] = []
    proof_certificates: list[dict[str, Any]] = []
    shadow_receipts: list[dict[str, Any]] = []
    shadow_gate_rejected: list[dict[str, Any]] = []
    registry_roots: list[str] = []
    newly_crystallized_names: list[str] = []
    reflex_drafts_scanned = 0
    reflex_drafts_rejected: list[dict[str, Any]] = []
    reflex_drafts_graduated: list[dict[str, Any]] = []
    depot_available = _is_depot_available()

    new_entries: list[dict[str, Any]] = []
    new_bytes_read = 0
    cursor_advanced = False
    budget_hit = False

    # 0. Ingest, filter, shadow-verify, and graduate genuine multi-step reflex_drafts/
    # BEFORE the 2 MiB transcript byte-cap scan so large WAL files can never starve
    # draft graduation (#9998).
    if time.monotonic() < deadline:
        (
            d_scanned,
            d_rejected,
            d_graduated,
            d_receipts,
            d_gate_rejected,
            d_names,
            d_budget_hit,
            d_cursor_advanced,
        ) = _ingest_reflex_drafts(
            repo_root,
            store_dir=store_dir,
            staged_dir=staged_dir,
            shadow_receipts_dir=shadow_receipts_dir,
            auto_activate=auto_activate,
            dry_run=dry_run,
            deadline=deadline,
            shadow_replay_fn=shadow_replay_fn,
            expected_shadow_digest=expected_shadow_digest,
            cursor_state=cursor_state,
        )
        reflex_drafts_scanned += d_scanned
        reflex_drafts_rejected.extend(d_rejected)
        reflex_drafts_graduated.extend(d_graduated)
        shadow_receipts.extend(d_receipts)
        shadow_gate_rejected.extend(d_gate_rejected)
        if d_budget_hit:
            budget_hit = True
        if d_cursor_advanced:
            cursor_advanced = True
        for d_item in d_graduated:
            graduated_packs.append(d_item)
            d_sid = d_item["skill_id"]
            if auto_activate:
                activated_packs.append(d_sid)
            else:
                staged_packs.append(d_sid)
        for d_name in d_names:
            if d_name not in newly_crystallized_names:
                newly_crystallized_names.append(d_name)

    for rel_path in DEFAULT_WAL_RELPATHS:
        if time.monotonic() >= deadline or bytes_remaining <= 0:
            budget_hit = True
            break
        target = repo_root / rel_path
        entries, read_bytes, advanced, hit = _read_file_incremental(
            target,
            cursor_files,
            deadline=deadline,
            max_bytes_remaining=bytes_remaining,
            chunk_bytes=chunk_bytes,
        )
        new_entries.extend(entries)
        new_bytes_read += read_bytes
        bytes_remaining -= read_bytes
        if advanced:
            cursor_advanced = True
        if hit:
            budget_hit = True
            break

    # 1. Atomic Motif Graduation via mine_and_graduate()
    # Process any newline-aligned chunk we already read even when the byte cap set
    # budget_hit=True, so large WAL files never starve motif graduation (#10067).
    if new_entries and time.monotonic() < deadline:
        target_store = store_dir if auto_activate else staged_dir
        target_store.mkdir(parents=True, exist_ok=True)
        fd, tmp_wal_name = tempfile.mkstemp(prefix=".crystallizer_wal_", suffix=".jsonl")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                for entry in new_entries:
                    fh.write(json.dumps(entry, sort_keys=True) + "\n")
                fh.flush()
            remaining_sec = max(0.05, min(DEFAULT_TIMEOUT_SEC, deadline - time.monotonic()))
            graduated_items: list[dict[str, Any]] = []
            if shadow_verify:
                report = mine_and_graduate(
                    tmp_wal_name,
                    store_dir=target_store,
                    repo_root=repo_root,
                    shadow_cwd=repo_root,
                    timeout_sec=remaining_sec,
                    deadline=deadline,
                )
                for rcpt in report.receipts:
                    if rcpt.status == "graduated":
                        graduated_items.append(
                            {
                                "skill_id": rcpt.skill_id,
                                "script_sha256": rcpt.script_sha256,
                                "sha256": rcpt.script_sha256,
                                "manifest_path": rcpt.manifest_path,
                                "script_path": rcpt.script_path,
                            }
                        )
            else:
                mine_res = mine_wal_motifs(tmp_wal_name, emit_receipt=False)
                for motif in mine_res.get("motifs") or []:
                    motif_sha = str(
                        motif.get("digest_sha256")
                        if isinstance(motif, Mapping)
                        else getattr(motif, "digest_sha256", "")
                    )
                    if not motif_sha:
                        continue
                    skill_id = f"wal-motif-{motif_sha[:12]}"
                    skill_dir = target_store / skill_id
                    steps = (
                        motif.get("steps")
                        if isinstance(motif, Mapping)
                        else getattr(motif, "steps", ())
                    ) or ()
                    compiled_steps = _compile_manifest_steps(list(steps))
                    script_src = _generate_executable_v1_script(
                        skill_id=skill_id,
                        version=1,
                        steps=compiled_steps,
                    )
                    now_iso = _utc_iso()
                    _manifest_obj, manifest_payload, script_sha = _build_sealed_v1_manifest(
                        skill_id=skill_id,
                        workflow_name=skill_id,
                        steps=compiled_steps,
                        script_src=script_src,
                        provenance="live_execution",
                        now_iso=now_iso,
                        extra_meta={"motif_sha256": motif_sha},
                    )
                    manifest_path = skill_dir / "manifest.json"
                    v1_manifest_path = skill_dir / "v1.manifest.json"
                    script_path = skill_dir / "v1.py"
                    legacy_script_path = skill_dir / "script.py"
                    if not dry_run:
                        # Gate check runs before writing pack artifacts so rejected motifs leave zero files.
                        pre_decision = verify_and_persist_shadow_receipt(
                            list(steps),
                            motif_id=skill_id,
                            receipts_dir=shadow_receipts_dir,
                            shadow_replay=shadow_replay_fn,
                            expected_shadow_digest=expected_shadow_digest,
                            dry_run=dry_run,
                            auto_activate=auto_activate,
                        )
                        if not pre_decision.passed:
                            shadow_gate_rejected.append(
                                {
                                    "skill_id": skill_id,
                                    "motif_id": skill_id,
                                    "reason": pre_decision.rejection_reason,
                                }
                            )
                            continue
                        skill_dir.mkdir(parents=True, exist_ok=True)
                        script_path.write_text(script_src, encoding="utf-8", newline="\n")
                        legacy_script_path.write_text(script_src, encoding="utf-8", newline="\n")
                        _atomic_write_json(manifest_path, manifest_payload)
                        _atomic_write_json(v1_manifest_path, manifest_payload)
                        _atomic_write_json(
                            skill_dir / "health.json",
                            {
                                "skill_id": skill_id,
                                "version": 1,
                                "state": "healthy",
                                "updated_at_utc": _utc_iso(),
                            },
                        )
                    else:
                        pre_decision = None
                    graduated_items.append(
                        {
                            "skill_id": skill_id,
                            "script_sha256": script_sha,
                            "sha256": script_sha,
                            "manifest_path": str(manifest_path),
                            "script_path": str(script_path),
                            "_manifest_payload": manifest_payload,
                            "_steps": list(steps),
                            "_shadow_decision": pre_decision,
                        }
                    )

            for item in graduated_items:
                if time.monotonic() >= deadline:
                    budget_hit = True
                    break
                manifest_payload_cached = item.pop("_manifest_payload", None)
                candidate_steps = item.pop("_steps", None)
                pre_decision = item.pop("_shadow_decision", None)
                skill_id = item["skill_id"]
                script_sha = item["script_sha256"]
                manifest_path_str = item["manifest_path"]

                manifest_payload: dict[str, Any] | None = (
                    dict(manifest_payload_cached)
                    if isinstance(manifest_payload_cached, Mapping)
                    else None
                )
                if manifest_payload is None and manifest_path_str and Path(manifest_path_str).is_file():
                    try:
                        loaded = json.loads(Path(manifest_path_str).read_text(encoding="utf-8"))
                        if isinstance(loaded, Mapping):
                            manifest_payload = dict(loaded)
                    except (OSError, json.JSONDecodeError, ValueError):
                        manifest_payload = None

                if pre_decision is not None:
                    decision = pre_decision
                else:
                    steps_for_gate = candidate_steps
                    if steps_for_gate is None and isinstance(manifest_payload, Mapping):
                        steps_for_gate = manifest_payload.get("steps")
                    decision = verify_and_persist_shadow_receipt(
                        steps_for_gate if steps_for_gate is not None else (),
                        motif_id=skill_id,
                        receipts_dir=shadow_receipts_dir,
                        shadow_replay=shadow_replay_fn,
                        expected_shadow_digest=expected_shadow_digest,
                        dry_run=dry_run,
                        auto_activate=auto_activate,
                    )

                if not decision.passed:
                    shadow_gate_rejected.append(
                        {
                            "skill_id": skill_id,
                            "motif_id": skill_id,
                            "reason": decision.rejection_reason,
                        }
                    )
                    continue

                item["shadow_receipt_path"] = decision.receipt_path
                item["shadow_receipt_digest"] = decision.receipt_digest
                shadow_receipts.append(decision.to_dict())

                graduated_packs.append(item)
                if skill_id not in newly_crystallized_names:
                    newly_crystallized_names.append(skill_id)
                if auto_activate:
                    activated_packs.append(skill_id)
                else:
                    staged_packs.append(skill_id)
                    if not dry_run:
                        _append_pre_invocation_notice(
                            repo_root,
                            {
                                "kind": "staged_smartscript",
                                "skill_id": skill_id,
                                "sha256": script_sha,
                                "action": "fractalpus smartscripts activate",
                                "timestamp_utc": _utc_iso(),
                            },
                        )

                if depot_available and manifest_payload is not None:
                    cert_receipt = _verify_manifest_static_receipt(
                        manifest_payload,
                        pack_id=skill_id,
                    )
                    if cert_receipt is not None:
                        proof_certificates.append(cert_receipt)

                if legacy_opt_in_requested and not dry_run:
                    federation_blocked.append(
                        {
                            "pack_id": skill_id,
                            "violations": ["p0_outbound_sync_locked_default_off"],
                        }
                    )
        except Exception as exc:  # noqa: BLE001
            federation_blocked.append(
                {"pack_id": "graduation_pipeline", "violations": [f"{type(exc).__name__}: {exc}"]}
            )
        finally:
            try:
                os.unlink(tmp_wal_name)
            except OSError:
                pass

    # 2. Higher-Order Modular Chain Composition (S0 -> S1 -> S2)
    chains = _detect_repeated_chains(new_entries)
    for chain, count in chains:
        payload = _build_meta_smartscript_payload(chain, count)
        slug = payload["slug"]
        out_path = compositions_dir / f"{slug}.smartscript.json"
        if not dry_run:
            _atomic_write_json(out_path, payload)
        composed_packs.append(
            {
                "slug": slug,
                "chain": list(chain),
                "occurrences": count,
                "sha256": payload["sha256"],
                "path": str(out_path),
            }
        )
        if auto_activate:
            activated_packs.append(slug)
        else:
            staged_packs.append(slug)
            if not dry_run:
                _append_pre_invocation_notice(
                    repo_root,
                    {
                        "kind": "staged_composition",
                        "slug": slug,
                        "sha256": payload["sha256"],
                        "action": "fractalpus smartscripts activate",
                        "timestamp_utc": _utc_iso(),
                    },
                )
        if depot_available:
            cert_receipt = _verify_manifest_static_receipt(payload, pack_id=slug)
            if cert_receipt is not None:
                proof_certificates.append(cert_receipt)
        if legacy_opt_in_requested and not dry_run:
            federation_blocked.append(
                {
                    "pack_id": slug,
                    "violations": ["p0_outbound_sync_locked_default_off"],
                }
            )

    if depot_available:
        roots_to_register: list[tuple[str, Path]] = [
            ("compositions", compositions_dir),
            ("depot_packs", depot_packs_dir),
            ("store", store_dir),
        ]
        registry, _depot, reg_roots = _create_depot_and_registry(roots_to_register)
        registry_roots.extend(reg_roots)
        if registry is not None and federation_opt_in and time.monotonic() < deadline:
            try:
                registry.list_packs()
            except Exception:  # noqa: BLE001, S110
                pass

    if not dry_run and cursor_advanced:
        save_crystallizer_cursor(cursor_path, cursor_state)

    if not dry_run:
        notices_path = repo_root / PENDING_NOTICES_RELPATH
        try:
            if (
                notices_path.is_file()
                and notices_path.stat().st_size >= PENDING_NOTICES_BYTE_LIMIT
            ):
                with acquire_pending_notices_lock(notices_path):
                    existing_n, acked_n = _load_notices_wal_unlocked(notices_path)
                    payload = _compact_notices_payload(existing_n, acked_n)
                    _atomic_write_json(notices_path, payload)
        except (OSError, TimeoutError):
            pass

    return {
        "new_bytes_read": new_bytes_read,
        "cursor_advanced": cursor_advanced,
        "budget_hit": budget_hit,
        "graduated_packs": graduated_packs,
        "composed_packs": composed_packs,
        "staged_packs": staged_packs,
        "activated_packs": activated_packs,
        "federated_packs": federated_packs,
        "federation_blocked": federation_blocked,
        "proof_certificates": proof_certificates,
        "shadow_receipts": shadow_receipts,
        "shadow_gate_rejected": shadow_gate_rejected,
        "registry_roots": registry_roots,
        "newly_crystallized_names": sorted(newly_crystallized_names),
        "newly_crystallized_count": len(newly_crystallized_names),
        "reflex_drafts_scanned": reflex_drafts_scanned,
        "reflex_drafts_rejected": reflex_drafts_rejected,
        "reflex_drafts_graduated": reflex_drafts_graduated,
    }


def run_smartscript_crystallizer_tick(
    repo_root: Path | str,
    config: Mapping[str, Any] | None = None,
    *,
    dry_run: bool | None = None,
) -> dict[str, Any]:
    """Execute one bounded, incremental SmartScript crystallizer autopilot tick."""
    calls_ssdepot = _is_depot_available()
    depot_version = _get_depot_version()
    t0 = time.monotonic()
    cfg = config if isinstance(config, Mapping) else {}
    effective_dry_run = bool(dry_run) if dry_run is not None else bool(cfg.get("dry_run", False))
    time_budget_ms = min(
        float(cfg.get("time_budget_ms", DEFAULT_TIME_BUDGET_MS)),
        499.0,
    )
    deadline = t0 + (max(1.0, time_budget_ms) / 1000.0)

    repos = _resolve_enrolled_repos(Path(repo_root), cfg)
    repos_processed = 0
    budget_hit = False
    new_bytes_read = 0
    cursor_advanced = False
    graduated_packs: list[dict[str, Any]] = []
    composed_packs: list[dict[str, Any]] = []
    staged_packs: list[str] = []
    activated_packs: list[str] = []
    federated_packs: list[str] = []
    federation_blocked: list[dict[str, Any]] = []
    proof_certificates: list[dict[str, Any]] = []
    shadow_receipts: list[dict[str, Any]] = []
    shadow_gate_rejected: list[dict[str, Any]] = []
    registry_roots: list[str] = []
    newly_crystallized_names: list[str] = []
    reflex_drafts_scanned = 0
    reflex_drafts_rejected: list[dict[str, Any]] = []
    reflex_drafts_graduated: list[dict[str, Any]] = []

    try:
        for repo in repos:
            if time.monotonic() >= deadline:
                budget_hit = True
                break
            res = _process_repo(repo, cfg, dry_run=effective_dry_run, deadline=deadline)
            repos_processed += 1
            new_bytes_read += int(res["new_bytes_read"])
            cursor_advanced = cursor_advanced or bool(res["cursor_advanced"])
            budget_hit = budget_hit or bool(res["budget_hit"])
            graduated_packs.extend(res["graduated_packs"])
            composed_packs.extend(res["composed_packs"])
            staged_packs.extend(res["staged_packs"])
            activated_packs.extend(res["activated_packs"])
            federated_packs.extend(res["federated_packs"])
            federation_blocked.extend(res["federation_blocked"])
            proof_certificates.extend(res.get("proof_certificates", []))
            shadow_receipts.extend(res.get("shadow_receipts", []))
            shadow_gate_rejected.extend(res.get("shadow_gate_rejected", []))
            for root_str in res.get("registry_roots", []):
                if root_str not in registry_roots:
                    registry_roots.append(root_str)
            reflex_drafts_scanned += int(res.get("reflex_drafts_scanned", 0))
            reflex_drafts_rejected.extend(res.get("reflex_drafts_rejected", []))
            reflex_drafts_graduated.extend(res.get("reflex_drafts_graduated", []))
            for name in res.get("newly_crystallized_names", []):
                if name not in newly_crystallized_names:
                    newly_crystallized_names.append(name)

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 3)
        sorted_crystallized = sorted(newly_crystallized_names)
        status = (
            "budget_exhausted"
            if (budget_hit and not sorted_crystallized)
            else (
                "idle"
                if (new_bytes_read == 0 and reflex_drafts_scanned == 0)
                else "ok"
            )
        )
        static_proof_verified = bool(
            calls_ssdepot
            and all(bool(c.get("verified")) for c in proof_certificates)
        )
        return {
            "status": status,
            "subsystem": SUBSYSTEM_NAME,
            "timestamp_utc": _utc_iso(),
            "dry_run": effective_dry_run,
            "elapsed_ms": elapsed_ms,
            "budget_hit": budget_hit,
            "repos_processed": repos_processed,
            "graduated_packs": graduated_packs,
            "composed_packs": composed_packs,
            "staged_packs": staged_packs,
            "activated_packs": activated_packs,
            "federated_packs": federated_packs,
            "federation_blocked": federation_blocked,
            "new_bytes_read": new_bytes_read,
            "cursor_advanced": cursor_advanced,
            "calls_ssdepot": calls_ssdepot,
            "depot_version": depot_version,
            "proof_certificates": proof_certificates,
            "proof_certificate": proof_certificates[-1] if proof_certificates else None,
            "static_proof_verified": static_proof_verified,
            "shadow_receipts": shadow_receipts,
            "shadow_gate_rejected": shadow_gate_rejected,
            "registry_roots": registry_roots,
            "newly_crystallized_names": sorted_crystallized,
            "newly_crystallized_count": len(sorted_crystallized),
            "reflex_drafts_scanned": reflex_drafts_scanned,
            "reflex_drafts_rejected": reflex_drafts_rejected,
            "reflex_drafts_graduated": reflex_drafts_graduated,
        }
    except Exception as exc:  # noqa: BLE001
        static_proof_verified = bool(
            calls_ssdepot
            and proof_certificates
            and all(bool(c.get("verified")) for c in proof_certificates)
        )
        sorted_crystallized = sorted(newly_crystallized_names)
        return {
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "subsystem": SUBSYSTEM_NAME,
            "timestamp_utc": _utc_iso(),
            "dry_run": effective_dry_run,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3),
            "budget_hit": budget_hit,
            "repos_processed": repos_processed,
            "graduated_packs": graduated_packs,
            "composed_packs": composed_packs,
            "staged_packs": staged_packs,
            "activated_packs": activated_packs,
            "federated_packs": federated_packs,
            "federation_blocked": federation_blocked,
            "new_bytes_read": new_bytes_read,
            "cursor_advanced": cursor_advanced,
            "calls_ssdepot": calls_ssdepot,
            "depot_version": depot_version,
            "proof_certificates": proof_certificates,
            "proof_certificate": proof_certificates[-1] if proof_certificates else None,
            "static_proof_verified": static_proof_verified,
            "shadow_receipts": shadow_receipts,
            "shadow_gate_rejected": shadow_gate_rejected,
            "registry_roots": registry_roots,
            "newly_crystallized_names": sorted_crystallized,
            "newly_crystallized_count": len(sorted_crystallized),
            "reflex_drafts_scanned": reflex_drafts_scanned,
            "reflex_drafts_rejected": reflex_drafts_rejected,
            "reflex_drafts_graduated": reflex_drafts_graduated,
        }


SUBSYSTEM_SPEC: dict[str, Any] = {
    "name": SUBSYSTEM_NAME,
    "cadence_sec": DEFAULT_CADENCE_SEC,
    "timeout_sec": DEFAULT_TIMEOUT_SEC,
    "run": run_smartscript_crystallizer_tick,
}

__all__ = [
    "CURSOR_SCHEMA_VERSION",
    "DEFAULT_CADENCE_SEC",
    "DEFAULT_CHUNK_BYTES",
    "DEFAULT_CURSOR_RELPATH",
    "DEFAULT_MAX_BYTES_PER_TICK",
    "DEFAULT_REFLEX_DRAFTS_RELPATH",
    "DEFAULT_TIMEOUT_SEC",
    "DEFAULT_TIME_BUDGET_MS",
    "DEFAULT_WAL_RELPATHS",
    "PENDING_NOTICES_BYTE_LIMIT",
    "PENDING_NOTICES_LOCK_NAME",
    "PENDING_NOTICES_RELPATH",
    "PENDING_NOTICES_SCHEMA_VERSION",
    "SUBSYSTEM_NAME",
    "SUBSYSTEM_SPEC",
    "acquire_pending_notices_lock",
    "append_pending_pre_invocation_notice",
    "drain_pending_pre_invocation_notices",
    "is_auto_activate_enabled",
    "is_federation_opt_in_enabled",
    "load_crystallizer_cursor",
    "passes_bucket_a_scrub",
    "quarantine_corrupt_notices_file",
    "run_smartscript_crystallizer_tick",
    "save_crystallizer_cursor",
]
