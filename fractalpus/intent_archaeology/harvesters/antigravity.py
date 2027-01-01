"""Drop-in local prompt harvester cell for Antigravity session transcripts.

Scans ``~/.gemini/antigravity/brain/*/.system_generated/logs/transcript*.jsonl``
(or custom roots passed for testing), strictly verifies workspace/repo_root
ownership, and extracts ONLY direct human user turns.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.intent_archaeology.airgap import (
    AIRGAP_REL_DIR,
    AirgapViolationError,
    ensure_airgap_exclude,
)
from fractalpus.intent_archaeology.harvesters import (
    HarvestedPromptV1,
    HarvesterScanResult,
    HarvesterSpec,
    canonicalize_repo_path,
    is_automated_or_boilerplate_prompt,
    make_prompt_id,
    normalize_timestamp_utc,
)

HARVEST_INDEX_FILENAME = "harvest_index.json"
HARVEST_INDEX_SCHEMA_VERSION = "AntigravityHarvestIndexV2"
_SIDECAR_NAMES: tuple[str, ...] = ("metadata.json", "session.json", "conversation.json")
_PREFILTER_CHUNK_BYTES = 1 << 16
_PROGRESS_INTERVAL = 2000

_USER_REQUEST_RE = re.compile(
    r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>",
    re.DOTALL | re.IGNORECASE,
)
_SWARM_BRIEF_RE = re.compile(
    r"^(?:/swarm(?:\s|$)|##\s+Pre-Dispatch Binding\b|\[FRACTAL-TOPOLOGY GUARD\])",
    re.IGNORECASE | re.MULTILINE,
)
_SYS_MSG_TAG = "SYSTEM_MESSAGE"
_ADDITIONAL_METADATA_RE = re.compile(r"<ADDITIONAL_METADATA>(.*?)</ADDITIONAL_METADATA>", re.DOTALL | re.IGNORECASE)
_STRIP_ENVELOPE_PATTERNS: tuple[re.Pattern[str], ...] = (
    _ADDITIONAL_METADATA_RE,
    re.compile(f"<{_SYS_MSG_TAG}>.*?</{_SYS_MSG_TAG}>", re.DOTALL | re.IGNORECASE),
)
_ACTIVE_WORKSPACES_RE = re.compile(
    r"Active Workspaces:\s*((?:\s*-\s*[^\r\n]+\r?\n?)+)",
    re.IGNORECASE,
)
_CWD_LINE_RE = re.compile(
    r"(?:Command Working Directory|workspace_root|repo_root|cwd)\s*:\s*([^\r\n<]+)",
    re.IGNORECASE,
)
_WORKSPACE_KV_RE = re.compile(
    r"\bworkspace\s*=\s*([^\s,;<>\"'\r\n]+)",
    re.IGNORECASE,
)


def default_antigravity_roots() -> list[Path]:
    env_root = os.environ.get("ANTIGRAVITY_BRAIN_ROOT", "").strip()
    if env_root:
        return [Path(env_root).expanduser()]
    return [Path.home() / ".gemini" / "antigravity" / "brain"]


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                kind = str(item.get("type") or "").lower()
                if kind in ("tool_result", "function_response", "tool_use", "function_call"):
                    continue
                val = item.get("text") or item.get("content")
                if isinstance(val, str):
                    parts.append(val)
        return "\n".join(parts)
    if isinstance(content, Mapping):
        val = content.get("text") or content.get("content")
        if isinstance(val, str):
            return val
    return ""


def _session_workspace_status(rec: Mapping[str, Any], resolved_root: Path) -> bool | None:
    """True for target, False for conflicting ownership, None for no evidence."""
    role = str(rec.get("role") or rec.get("sender") or rec.get("author") or "").strip().lower()
    rec_type = str(rec.get("type") or rec.get("kind") or rec.get("event") or "").strip().lower()
    source = str(rec.get("source") or "").strip().lower()
    if rec_type == "planner_response":
        return _workspace_status(_planner_paths(rec), resolved_root, tool_paths=True)
    if rec_type == "user_input" and _is_direct_human_turn(rec):
        # Only the harness envelope can assert ownership. Never scan the request itself.
        text = _USER_REQUEST_RE.sub("", _extract_content_text(_extract_raw_payload(rec)))
        metadata = "\n".join(_ADDITIONAL_METADATA_RE.findall(text))
        paths = _extract_workspace_paths_from_record(rec)
        paths.extend(_context_paths(metadata))
        return _workspace_status(paths, resolved_root)
    if role in ("user", "human", "assistant", "model", "agent", "tool") or source in (
        "model", "agent", "tool", "user", "user_explicit", "human",
    ):
        return None
    if role in ("system", "developer") or source in ("system", "system_sdk") or rec_type in (
        "system", "system_message", "metadata", "session_meta", "context",
    ):
        paths = _extract_workspace_paths_from_record(rec)
        paths.extend(_context_paths(_extract_content_text(_extract_raw_payload(rec))))
        return _workspace_status(paths, resolved_root)
    # Legacy role-less records may carry structured session metadata.
    if not role and not _is_direct_human_turn(rec):
        return _workspace_status(_extract_workspace_paths_from_record(rec), resolved_root)
    return None


def _planner_paths(rec: Mapping[str, Any]) -> Iterator[str]:
    calls = rec.get("tool_calls")
    if not isinstance(calls, list):
        return
    for call in calls:
        if not isinstance(call, Mapping):
            continue
        args = call.get("args") or call.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                continue
        if not isinstance(args, Mapping):
            continue
        for key, value in args.items():
            if key.lower().replace("_", "") in {
                "path", "filepath", "absolutepath", "targetfile", "searchpath", "directory",
                "cwd", "workingdirectory", "workspace", "workspaceroot", "reporoot",
            } and isinstance(value, str) and _is_absolute_workspace_path(value):
                yield value


def _workspace_status(
    paths: Iterable[str], resolved_root: Path, *, tool_paths: bool = False,
) -> bool | None:
    """Explicit workspaces are binding. Incidental tool reads outside Git are neutral."""
    matched = None
    for raw in set(paths):
        try:
            path = Path(raw.strip().strip("\"'")).resolve()
            if path.is_relative_to(Path.home() / ".gemini"):
                continue
            if path.is_relative_to(resolved_root):
                # A nested checkout can belong to another repository.
                for parent in (path, *path.parents):
                    if parent == resolved_root:
                        break
                    marker = parent / ".git"
                    if marker.exists():
                        if not marker.is_file():
                            return False
                        gitdir = marker.read_text(encoding="utf-8").strip().removeprefix("gitdir: ")
                        if not (parent / gitdir).resolve().is_relative_to(resolved_root / ".git" / "worktrees"):
                            return False
                        break
                matched = True
            elif not tool_paths or any((p / ".git").exists() for p in (path, *path.parents)):
                return False
        except (OSError, ValueError, RuntimeError):
            return False
    return matched


def _is_absolute_workspace_path(raw: str) -> bool:
    cleaned = raw.strip().strip("\"'")
    if not cleaned:
        return False
    return Path(cleaned).is_absolute() or bool(re.match(r"^[A-Za-z]:[\\/]", cleaned))


def _extract_workspace_paths_from_record(rec: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("workspace", "workspace_root", "repo_root", "cwd", "project_root", "working_directory"):
        val = rec.get(key)
        if isinstance(val, str) and _is_absolute_workspace_path(val):
            paths.append(val.strip())
    for list_key in ("workspaces", "active_workspaces", "workspace_roots"):
        val = rec.get(list_key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and _is_absolute_workspace_path(item):
                    paths.append(item.strip())
    meta = rec.get("metadata")
    if isinstance(meta, Mapping):
        paths.extend(_extract_workspace_paths_from_record(meta))

    return paths


def _context_paths(text: str) -> Iterator[str]:
    for block in _ACTIVE_WORKSPACES_RE.findall(text):
        for line in block.splitlines():
            cleaned = line.strip().lstrip("-").strip()
            if _is_absolute_workspace_path(cleaned):
                yield cleaned
    for value in _CWD_LINE_RE.findall(text):
        if _is_absolute_workspace_path(value):
            yield value.strip()
    for value in _WORKSPACE_KV_RE.findall(text):
        if _is_absolute_workspace_path(value):
            yield value.strip()


def _read_session_sidecar_paths(sidecar_paths: Sequence[Path]) -> list[str]:
    paths: list[str] = []
    for sidecar in sidecar_paths:
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(data, Mapping):
            paths.extend(_extract_workspace_paths_from_record(data))
    return paths


def _chunk_has_foreign_authoritative_workspace(chunk: bytes, resolved_root: Path) -> bool:
    """Return True if any complete JSONL line in ``chunk`` names a foreign authoritative workspace."""
    nl = chunk.rfind(b"\n")
    if nl <= 0:
        return False
    for raw_line in chunk[:nl].splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        low = stripped.lower()
        if not any(tok.encode("ascii") in low for tok in _WORKSPACE_HINT_TOKENS):
            continue
        try:
            obj = json.loads(stripped.decode("utf-8-sig", errors="replace"))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if _session_workspace_status(obj, resolved_root) is False:
            return True
    return False


def _file_contains_needle_ci(
    path: Path,
    needle_lower: bytes,
    *,
    resolved_root: Path | None = None,
) -> bool | None:
    """Stream-check raw file bytes for case-insensitive ``needle_lower``.

    On the first chunk, also checks complete JSONL lines for a foreign authoritative
    workspace so large non-matching transcripts short-circuit after a single read.
    Returns ``True`` if found, ``False`` for a known foreign workspace,
    or ``None`` for missing evidence (a companion transcript may contain it).
    """
    overlap = max(0, len(needle_lower) - 1)
    tail = b""
    first_chunk = True
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(_PREFILTER_CHUNK_BYTES)
                if not chunk:
                    break
                hay = (tail + chunk).lower()
                if needle_lower in hay:
                    return True
                if first_chunk:
                    first_chunk = False
                    if resolved_root is not None and _chunk_has_foreign_authoritative_workspace(
                        chunk, resolved_root
                    ):
                        return False
                if overlap:
                    tail = hay[-overlap:]
    except OSError:
        return None
    return None


def _load_harvest_index(index_path: Path, resolved_root: Path) -> dict[str, dict[str, Any]]:
    """Load incremental harvest cache scoped strictly to ``resolved_root`` (fail-open)."""
    if not index_path.is_file():
        return {}
    try:
        data = json.loads(index_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, Mapping):
        return {}
    if data.get("schema_version") != HARVEST_INDEX_SCHEMA_VERSION:
        return {}
    cached_root = str(data.get("repo_root") or "")
    if not cached_root or canonicalize_repo_path(cached_root) != canonicalize_repo_path(resolved_root):
        return {}
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, Mapping):
        return {}
    clean_entries: dict[str, dict[str, Any]] = {}
    for key, val in raw_entries.items():
        if isinstance(key, str) and isinstance(val, Mapping) and isinstance(val.get("sig"), list):
            clean_entries[key] = dict(val)
    return clean_entries


def _save_harvest_index(
    resolved_root: Path,
    index_path: Path,
    entries: Mapping[str, Mapping[str, Any]],
) -> bool:
    """Atomically write incremental harvest cache under airgapped ``.ops/intent_archaeology/``."""
    try:
        ensure_airgap_exclude(resolved_root, probe_filename=HARVEST_INDEX_FILENAME, create_dir=True)
    except (AirgapViolationError, OSError, subprocess.SubprocessError):
        return False
    payload = {
        "schema_version": HARVEST_INDEX_SCHEMA_VERSION,
        "repo_root": resolved_root.as_posix(),
        "updated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "entry_count": len(entries),
        "entries": dict(entries),
    }
    tmp_path: Path | None = None
    try:
        index_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".harvest_index.",
            suffix=".tmp",
            dir=str(index_path.parent),
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, separators=(",", ":"), ensure_ascii=False)
            fh.write("\n")
        os.replace(str(tmp_path), str(index_path))
        tmp_path = None
        return True
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def _prompt_to_cache_dict(p: HarvestedPromptV1) -> dict[str, Any]:
    return {
        "prompt_id": p.prompt_id,
        "source_harness": p.source_harness,
        "session_id": p.session_id,
        "timestamp_utc": p.timestamp_utc,
        "text": p.text,
        "char_len": p.char_len,
        "redactions_applied": p.redactions_applied,
        "repo_root": p.repo_root,
        "source_file": p.source_file,
    }


def _prompt_from_cache_dict(data: Mapping[str, Any]) -> HarvestedPromptV1 | None:
    try:
        text = str(data.get("text") or "")
        return HarvestedPromptV1(
            prompt_id=str(data["prompt_id"]),
            source_harness=str(data.get("source_harness") or "antigravity"),
            session_id=str(data.get("session_id") or ""),
            timestamp_utc=str(data.get("timestamp_utc") or ""),
            text=text,
            char_len=int(data.get("char_len") if data.get("char_len") is not None else len(text)),
            redactions_applied=int(data.get("redactions_applied") or 0),
            repo_root=str(data.get("repo_root") or ""),
            source_file=str(data.get("source_file") or ""),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _is_direct_human_turn(rec: Mapping[str, Any]) -> bool:
    role = str(rec.get("role") or rec.get("sender") or rec.get("author") or "").strip().lower()
    rec_type = str(rec.get("type") or rec.get("kind") or rec.get("event") or "").strip().lower()

    source = str(rec.get("source") or "").strip().lower()
    if source in ("system_sdk", "system", "model", "agent", "tool"):
        return False
    if role in ("assistant", "model", "system", "tool", "developer", "agent"):
        return False
    if rec_type in (
        "assistant",
        "model",
        "system",
        "tool",
        "tool_call",
        "tool_result",
        "function_call",
        "function_response",
        "system_message",
        "planner_response",
        "metadata",
        "session_meta",
    ):
        return False
    if rec.get("is_system") or rec.get("isSystem") or rec.get("is_tool_result"):
        return False

    if rec_type == "user_input":
        return source in ("user_explicit", "user", "human", "")
    if role in ("user", "human"):
        return True
    if rec_type in ("user", "human", "user_message", "user_request", "user_turn"):
        return True
    msg = rec.get("message")
    return isinstance(msg, Mapping) and str(msg.get("role") or "").strip().lower() in ("user", "human")


def _clean_user_text(raw: str) -> str:
    text = raw
    m = _USER_REQUEST_RE.search(text)
    if m is not None:
        text = m.group(1)
    for pat in _STRIP_ENVELOPE_PATTERNS:
        text = pat.sub("", text)
    return text.strip()


_WORKSPACE_HINT_TOKENS: tuple[str, ...] = (
    "workspace",
    "repo_root",
    "cwd",
    "project_root",
    "working_directory",
    "active workspaces",
    "command working directory",
    "planner_response",
)
_NON_HUMAN_ROLE_HINTS: tuple[str, ...] = (
    '"role":"assistant"',
    '"role": "assistant"',
    '"role":"tool"',
    '"role": "tool"',
    '"role":"model"',
    '"role": "model"',
)


def _should_parse_line(line: str) -> bool:
    """Conservatively skip lines that cannot be human turns or workspace records."""
    low = line.lower()
    return (
        "user" in low
        or "human" in low
        or not any(tok in low for tok in _NON_HUMAN_ROLE_HINTS)
        or any(tok in low for tok in _WORKSPACE_HINT_TOKENS)
    )


def _extract_raw_payload(rec: Mapping[str, Any]) -> Any:
    raw_payload = rec.get("content")
    if raw_payload is None:
        raw_payload = rec.get("text")
    if raw_payload is None and isinstance(rec.get("message"), Mapping):
        raw_payload = rec["message"].get("content")
    elif raw_payload is None and isinstance(rec.get("message"), str):
        raw_payload = rec.get("message")
    return raw_payload


def _iter_transcript_entries(
    brain_root: Path,
    *,
    since_mtime: float | None = None,
    newest_first: bool = False,
    deadline: float | None = None,
) -> Iterator[tuple[str, Path, Path, Path | None]]:
    """Lazily yield ``(session_id, session_dir, primary_path, full_path_or_none)``.

    Uses ``os.scandir`` cached stat metadata to avoid redundant NTFS syscalls
    on Windows and prunes entries older than ``since_mtime - 60.0`` before
    touching ``.system_generated/logs``.
    """
    if not brain_root.is_dir():
        return
    cutoff = (since_mtime - 60.0) if since_mtime is not None else None
    candidates: list[tuple[str, str, float]] = []
    try:
        with os.scandir(brain_root) as it:
            for entry in it:
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    st_mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                if cutoff is not None and st_mtime < cutoff:
                    continue
                candidates.append((entry.name, entry.path, st_mtime))
    except OSError:
        return

    if newest_first:
        candidates.sort(key=lambda item: (-item[2], item[0]))
    else:
        candidates.sort(key=lambda item: item[0])

    for name, entry_path, _st_mtime in candidates:
        if deadline is not None and time.monotonic() >= deadline:
            return
        session_dir = Path(entry_path)
        logs_dir = session_dir / ".system_generated" / "logs"
        if not logs_dir.is_dir():
            continue
        compact_t = logs_dir / "transcript.jsonl"
        full_t = logs_dir / "transcript_full.jsonl"
        if compact_t.is_file():
            yield (name, session_dir, compact_t, full_t if full_t.is_file() else None)
        elif full_t.is_file():
            yield (name, session_dir, full_t, None)
        else:
            extra = sorted(logs_dir.glob("transcript*.jsonl"))
            if extra:
                yield (name, session_dir, extra[0], None)


def _select_transcript_entries(
    brain_root: Path,
    *,
    since_mtime: float | None = None,
    newest_first: bool = False,
) -> list[tuple[str, Path, Path, Path | None]]:
    """Find ``(session_id, session_dir, primary_path, full_path_or_none)`` preferring compact transcripts."""
    return list(
        _iter_transcript_entries(
            brain_root,
            since_mtime=since_mtime,
            newest_first=newest_first,
        )
    )


def _select_transcript_files(brain_root: Path) -> list[tuple[str, Path, Path]]:
    """Find ``(session_id, session_dir, transcript_path)`` preferring compact transcripts."""
    return [(sid, sdir, primary) for sid, sdir, primary, _full in _select_transcript_entries(brain_root)]


def _has_foreign_authoritative_workspace(full_path: Path, resolved_root: Path) -> bool:
    """Fast streaming check on ``full_path`` for any foreign authoritative workspace record.

    Uses a fast workspace-token pre-filter without skipping lines based on nested role
    substrings, so the top-level source and role are always evaluated.
    Fails closed (returns True) on OSError.
    """
    try:
        with full_path.open("r", encoding="utf-8-sig", errors="replace") as full_fh:
            for line in full_fh:
                stripped = line.strip()
                if not stripped:
                    continue
                low = stripped.lower()
                if not any(tok in low for tok in _WORKSPACE_HINT_TOKENS):
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if _session_workspace_status(obj, resolved_root) is False:
                    return True
    except OSError:
        return True
    return False


def _count_non_empty_lines(path: Path) -> int | None:
    try:
        with path.open("rb") as fh:
            return sum(1 for line in fh if line.strip())
    except OSError:
        return None


def _should_prefer_full_over_compact(compact_path: Path, full_path: Path) -> bool:
    """Return True if ``full_path`` is strictly newer or has more lines than ``compact_path``."""
    try:
        compact_mtime = compact_path.stat().st_mtime
        full_mtime = full_path.stat().st_mtime
    except OSError:
        return False
    if full_mtime > compact_mtime:
        return True
    compact_lines = _count_non_empty_lines(compact_path)
    full_lines = _count_non_empty_lines(full_path)
    return compact_lines is not None and full_lines is not None and full_lines > compact_lines


def _hydrate_lines_from_full(
    full_path: Path,
    needed_indices: set[int],
    resolved_root: Path,
    *,
    all_human_indices: set[int] | None = None,
) -> tuple[dict[int, dict[str, Any]], set[int], bool]:
    """Stream ``full_path`` line-by-line, hydrate requested indices, and check workspace ownership.

    Also inspects every index in ``all_human_indices`` (including untruncated compact turns)
    so any turn whose corresponding full record carries a foreign per-record workspace path
    is returned in ``foreign_turn_indices`` and dropped.
    """
    check_indices = needed_indices | (all_human_indices or set())
    if not check_indices:
        return {}, set(), False
    hydrated: dict[int, dict[str, Any]] = {}
    foreign_turn_indices: set[int] = set()
    record_idx = -1
    try:
        with full_path.open("r", encoding="utf-8-sig", errors="replace") as full_fh:
            for line in full_fh:
                stripped = line.strip()
                if not stripped:
                    continue
                record_idx += 1
                if record_idx not in check_indices and not _should_parse_line(stripped):
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if _session_workspace_status(obj, resolved_root) is False:
                    return {}, set(), True
                if record_idx in check_indices:
                    rec_paths = _extract_workspace_paths_from_record(obj)
                    if _workspace_status(rec_paths, resolved_root) is False:
                        foreign_turn_indices.add(record_idx)
                if record_idx in needed_indices:
                    hydrated[record_idx] = obj
    except OSError:
        return {}, set(), True
    return hydrated, foreign_turn_indices, False


_IDENTITY_FIELDS: tuple[str, ...] = (
    "step_index",
    "id",
    "message_id",
    "role",
    "timestamp",
    "timestamp_utc",
    "created_at",
    "time",
)


def _can_hydrate_record(
    compact_rec: Mapping[str, Any],
    full_rec: Mapping[str, Any],
    resolved_root: Path,
) -> bool:
    """Validate that a hydrated full record is safe to substitute for a compact record."""
    if not _is_direct_human_turn(full_rec):
        return False
    matched_identity_count = 0
    for key in _IDENTITY_FIELDS:
        if key in compact_rec and key in full_rec:
            c_val = compact_rec[key]
            f_val = full_rec[key]
            if c_val is not None and f_val is not None:
                if key == "role":
                    if str(c_val).strip().lower() != str(f_val).strip().lower():
                        return False
                elif c_val != f_val:
                    return False
                else:
                    matched_identity_count += 1
    full_paths = _extract_workspace_paths_from_record(full_rec)
    if _workspace_status(full_paths, resolved_root) is False:
        return False
    full_clean = _clean_user_text(_extract_content_text(_extract_raw_payload(full_rec)))
    if not full_clean:
        return False
    if matched_identity_count == 0:
        compact_clean = _clean_user_text(_extract_content_text(_extract_raw_payload(compact_rec)))
        if not compact_clean:
            return False
        compact_prefix = compact_clean.rstrip(".…").strip()
        is_forward_expansion = len(full_clean) >= len(compact_clean) and (
            compact_clean in full_clean
            or (bool(compact_prefix) and full_clean.startswith(compact_prefix))
        )
        if not is_forward_expansion:
            return False
    return True


def _scan_transcript_file(
    transcript_path: Path,
    *,
    full_path: Path | None,
    resolved_root: Path,
    sidecar_matched: bool,
) -> tuple[int, list[tuple[int, dict[str, Any], bool]], bool, bool, float] | None:
    """Scan a single transcript JSONL file and return parsed metadata and human turns."""
    try:
        mtime = transcript_path.stat().st_mtime
    except OSError:
        return None

    workspace_matched = sidecar_matched
    human_turn_entries: list[tuple[int, dict[str, Any], bool]] = []
    valid_json_records = 0
    foreign_workspace_found = False
    record_idx = -1
    try:
        with transcript_path.open("r", encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                record_idx += 1
                if not _should_parse_line(stripped):
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                valid_json_records += 1
                status = _session_workspace_status(obj, resolved_root)
                if status is False:
                    foreign_workspace_found = True
                    break
                if status is True:
                    workspace_matched = True
                if _is_direct_human_turn(obj):
                    # Reject turn if per-record workspace metadata conflicts with target repo
                    rec_paths = _extract_workspace_paths_from_record(obj)
                    if _workspace_status(rec_paths, resolved_root) is False:
                        continue
                    truncated = obj.get("truncated_fields")
                    has_trunc = isinstance(truncated, list) and "content" in truncated
                    raw_payload = _extract_raw_payload(obj)
                    needs_hydration = bool(
                        full_path is not None
                        and full_path != transcript_path
                        and (has_trunc or not _extract_content_text(raw_payload).strip())
                    )
                    human_turn_entries.append((record_idx, obj, needs_hydration))
    except OSError:
        return None
    return valid_json_records, human_turn_entries, workspace_matched, foreign_workspace_found, mtime


def _discover_session_dirs(
    brain_root: Path,
    *,
    since_mtime: float | None = None,
    newest_first: bool = False,
) -> list[tuple[str, str]]:
    """List candidate ``(session_id, session_dir_str)`` entries using ``os.scandir``."""
    if not brain_root.is_dir():
        return []
    cutoff = (since_mtime - 60.0) if since_mtime is not None else None
    candidates: list[tuple[str, str, float]] = []
    try:
        with os.scandir(brain_root) as it:
            for entry in it:
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    st_mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                if cutoff is not None and st_mtime < cutoff:
                    continue
                candidates.append((entry.name, entry.path, st_mtime))
    except OSError:
        return []

    if newest_first:
        candidates.sort(key=lambda item: (-item[2], item[0]))
    else:
        candidates.sort(key=lambda item: item[0])
    return [(name, entry_path) for name, entry_path, _st_mtime in candidates]


def _inspect_session_dir(
    session_dir_str: str,
) -> tuple[Path, Path, Path | None, list[list[Any]], list[Path]] | None:
    """Resolve logs, stat signature, and existing sidecars using minimal syscalls."""
    logs_str = os.path.join(session_dir_str, ".system_generated", "logs")
    compact_str = os.path.join(logs_str, "transcript.jsonl")
    full_str = os.path.join(logs_str, "transcript_full.jsonl")
    compact_st: os.stat_result | None = None
    full_st: os.stat_result | None = None
    try:
        compact_st = os.stat(compact_str)
    except OSError:
        pass
    try:
        full_st = os.stat(full_str)
    except OSError:
        pass

    if compact_st is not None and not stat.S_ISDIR(compact_st.st_mode):
        primary_path = Path(compact_str)
        primary_sig = ["transcript.jsonl", int(compact_st.st_mtime_ns), int(compact_st.st_size)]
        if full_st is not None and not stat.S_ISDIR(full_st.st_mode):
            full_path: Path | None = Path(full_str)
            full_sig: list[Any] | None = [
                "transcript_full.jsonl",
                int(full_st.st_mtime_ns),
                int(full_st.st_size),
            ]
        else:
            full_path = None
            full_sig = None
    elif full_st is not None and not stat.S_ISDIR(full_st.st_mode):
        primary_path = Path(full_str)
        full_path = None
        primary_sig = ["transcript_full.jsonl", int(full_st.st_mtime_ns), int(full_st.st_size)]
        full_sig = None
    else:
        if not os.path.isdir(logs_str):
            return None
        logs_dir = Path(logs_str)
        extra = sorted(logs_dir.glob("transcript*.jsonl"))
        if not extra:
            return None
        primary_path = extra[0]
        full_path = None
        try:
            est = primary_path.stat()
            primary_sig = [primary_path.name, int(est.st_mtime_ns), int(est.st_size)]
        except OSError:
            primary_sig = [primary_path.name, -1, -1]
        full_sig = None

    sig: list[list[Any]] = [primary_sig]
    if full_sig is not None:
        sig.append(full_sig)

    existing_sidecars: list[Path] = []
    try:
        with os.scandir(session_dir_str) as it:
            sidecar_stats: list[tuple[str, int, int, str]] = []
            for entry in it:
                if entry.name in _SIDECAR_NAMES:
                    try:
                        st = entry.stat(follow_symlinks=True)
                    except OSError:
                        continue
                    if not stat.S_ISDIR(st.st_mode):
                        sidecar_stats.append(
                            (entry.name, int(st.st_mtime_ns), int(st.st_size), entry.path)
                        )
            for sname, mtime_ns, size, spath in sorted(sidecar_stats):
                sig.append([sname, mtime_ns, size])
                existing_sidecars.append(Path(spath))
    except OSError:
        pass

    return (Path(session_dir_str), primary_path, full_path, sig, existing_sidecars)


def _process_single_session(
    root_key: str,
    session_id: str,
    session_dir_str: str,
    *,
    resolved_root: Path,
    needle_lower: bytes | None,
    cached_entries: Mapping[str, Mapping[str, Any]],
    deadline: float | None,
) -> tuple[str | None, bool, bool, bool, list[HarvestedPromptV1], dict[str, Any] | None]:
    """Process one Antigravity session directory in a worker thread.

    Returns ``(cache_key, scanned_file, matched, cache_hit, prompts, new_cache_entry)``.
    """
    if deadline is not None and time.monotonic() >= deadline:
        return (None, False, False, False, [], None)

    inspected = _inspect_session_dir(session_dir_str)
    if inspected is None:
        return (None, False, False, False, [], None)

    _session_dir, transcript_path, full_path, sig, existing_sidecars = inspected
    cache_key = f"{root_key}::{session_id}"

    cached = cached_entries.get(cache_key)
    if cached is not None and cached.get("sig") == sig:
        if cached.get("matched") is False:
            return (cache_key, True, False, True, [], dict(cached))
        if cached.get("matched") is True and isinstance(cached.get("prompts"), list):
            restored: list[HarvestedPromptV1] = []
            all_valid = True
            for item in cached["prompts"]:
                if not isinstance(item, Mapping):
                    all_valid = False
                    break
                p = _prompt_from_cache_dict(item)
                if p is None:
                    all_valid = False
                    break
                restored.append(p)
            if all_valid:
                return (cache_key, True, True, True, restored, dict(cached))

    sidecar_candidates: list[str] = _read_session_sidecar_paths(existing_sidecars) if existing_sidecars else []
    sidecar_status = _workspace_status(sidecar_candidates, resolved_root)
    if sidecar_status is False:
        entry = {"sig": sig, "matched": False}
        return (cache_key, True, False, False, [], entry)

    # Fast raw-byte pre-filter BEFORE any JSON parsing or full-transcript line counting.
    active_transcript_path = transcript_path
    active_full_path = full_path
    if needle_lower is not None and not sidecar_status:
        hit = _file_contains_needle_ci(transcript_path, needle_lower, resolved_root=resolved_root)
        if hit is None and full_path is not None:
            # Truncation can hide the only workspace marker. Still validate both
            # transcripts if full matches, in case compact contains a conflict.
            hit = _file_contains_needle_ci(full_path, needle_lower, resolved_root=resolved_root)
        if not hit:
            return (cache_key, True, False, False, [], {"sig": sig, "matched": False})

    scan_result = _scan_transcript_file(
        active_transcript_path,
        full_path=active_full_path,
        resolved_root=resolved_root,
        sidecar_matched=bool(sidecar_status),
    )
    should_fallback = False
    if scan_result is None:
        if active_full_path is not None and active_full_path != active_transcript_path:
            should_fallback = True
        else:
            return (cache_key, True, False, False, [], {"sig": sig, "matched": False})
    else:
        valid_json_records, human_turn_entries, workspace_matched, foreign_workspace_found, mtime = scan_result
        if (
            (valid_json_records == 0 or len(human_turn_entries) == 0 or not workspace_matched)
            and not foreign_workspace_found
            and active_full_path is not None
            and active_full_path != active_transcript_path
        ):
            should_fallback = True

    if should_fallback and active_full_path is not None:
        active_transcript_path = active_full_path
        active_full_path = None
        fallback_result = _scan_transcript_file(
            active_transcript_path,
            full_path=None,
            resolved_root=resolved_root,
            sidecar_matched=bool(sidecar_status),
        )
        if fallback_result is None:
            return (cache_key, True, False, False, [], {"sig": sig, "matched": False})
        valid_json_records, human_turn_entries, workspace_matched, foreign_workspace_found, mtime = fallback_result

    # Authoritative session ownership: at least one workspace matches AND no conflicting foreign workspace
    if foreign_workspace_found or not workspace_matched:
        return (cache_key, True, False, False, [], {"sig": sig, "matched": False})

    # ONLY check whether transcript_full.jsonl is newer/longer AFTER compact matched repo_root.
    if (
        active_full_path is not None
        and active_full_path != active_transcript_path
        and _should_prefer_full_over_compact(active_transcript_path, active_full_path)
    ):
        full_scan = _scan_transcript_file(
            active_full_path,
            full_path=None,
            resolved_root=resolved_root,
            sidecar_matched=bool(sidecar_status),
        )
        if full_scan is not None:
            _, f_turns, f_ws, f_foreign, f_mtime = full_scan
            if f_foreign or not f_ws:
                return (cache_key, True, False, False, [], {"sig": sig, "matched": False})
            active_transcript_path = active_full_path
            active_full_path = None
            human_turn_entries, mtime = f_turns, f_mtime

    hydrated_by_idx: dict[int, dict[str, Any]] = {}
    full_turn_foreign_indices: set[int] = set()
    full_mtime: float | None = None
    if active_full_path is not None and active_full_path != active_transcript_path:
        try:
            full_mtime = active_full_path.stat().st_mtime
        except OSError:
            return (cache_key, True, False, False, [], {"sig": sig, "matched": False})
        needed_indices = {idx for idx, _rec, needs in human_turn_entries if needs}
        all_human_indices = {idx for idx, _rec, _needs in human_turn_entries}
        if all_human_indices:
            hydrated_by_idx, full_turn_foreign_indices, full_foreign_found = _hydrate_lines_from_full(
                active_full_path,
                needed_indices,
                resolved_root,
                all_human_indices=all_human_indices,
            )
            if full_foreign_found:
                return (cache_key, True, False, False, [], {"sig": sig, "matched": False})
        elif _has_foreign_authoritative_workspace(active_full_path, resolved_root):
            return (cache_key, True, False, False, [], {"sig": sig, "matched": False})

    extracted: list[HarvestedPromptV1] = []
    for line_idx, rec, _needs in human_turn_entries:
        if line_idx in full_turn_foreign_indices:
            continue
        candidate_full = hydrated_by_idx.get(line_idx)
        if candidate_full is not None and _can_hydrate_record(rec, candidate_full, resolved_root):
            effective_rec = candidate_full
            source_file = active_full_path.as_posix() if active_full_path is not None else active_transcript_path.as_posix()
            effective_mtime = full_mtime if full_mtime is not None else mtime
        else:
            effective_rec = rec
            source_file = active_transcript_path.as_posix()
            effective_mtime = mtime
        raw_payload = _extract_raw_payload(effective_rec)
        raw_text = _extract_content_text(raw_payload)
        cleaned = _clean_user_text(raw_text)
        if is_automated_or_boilerplate_prompt(cleaned) or _SWARM_BRIEF_RE.search(cleaned):
            continue

        ts = normalize_timestamp_utc(
            effective_rec.get("timestamp")
            or effective_rec.get("timestamp_utc")
            or effective_rec.get("created_at")
            or effective_rec.get("time"),
            fallback_mtime=effective_mtime,
        )
        pid = make_prompt_id("antigravity", session_id, ts, cleaned)
        extracted.append(
            HarvestedPromptV1(
                prompt_id=pid,
                source_harness="antigravity",
                session_id=session_id,
                timestamp_utc=ts,
                text=cleaned,
                char_len=len(cleaned),
                redactions_applied=0,
                repo_root=resolved_root.as_posix(),
                source_file=source_file,
            )
        )

    cache_entry = {
        "sig": sig,
        "matched": True,
        "prompts": [_prompt_to_cache_dict(p) for p in extracted],
    }
    return (cache_key, True, True, False, extracted, cache_entry)


def harvest_antigravity(
    repo_root: str | Path,
    *,
    roots: Sequence[Path] | None = None,
    since_mtime: float | None = None,
    max_scan_seconds: float | None = None,
    newest_first: bool = False,
) -> HarvesterScanResult:
    """Harvest repo-scoped human prompts from Antigravity brain transcript JSONLs."""
    resolved_root = Path(repo_root).resolve()
    scan_roots = [Path(r).expanduser() for r in (roots if roots is not None else default_antigravity_roots())]
    deadline = (
        time.monotonic() + max(0.0, float(max_scan_seconds))
        if max_scan_seconds is not None
        else None
    )

    repo_name = resolved_root.name
    needle_lower: bytes | None = (
        repo_name.lower().encode("utf-8") if (repo_name and repo_name.isascii()) else None
    )

    index_path = resolved_root / AIRGAP_REL_DIR / HARVEST_INDEX_FILENAME
    cached_entries = _load_harvest_index(index_path, resolved_root)
    updated_entries: dict[str, dict[str, Any]] = dict(cached_entries)

    work_items: list[tuple[str, str, str]] = []
    for root_dir in scan_roots:
        if deadline is not None and time.monotonic() >= deadline:
            break
        root_key = canonicalize_repo_path(root_dir)
        for session_id, session_dir_str in _discover_session_dirs(
            root_dir,
            since_mtime=since_mtime,
            newest_first=newest_first,
        ):
            work_items.append((root_key, session_id, session_dir_str))

    total_candidates = len(work_items)
    prompts: list[HarvestedPromptV1] = []
    files_scanned = 0
    matching_sessions = 0
    skipped_other_repo_sessions = 0
    cache_hits = 0
    cache_dirty = False
    seen_keys: set[str] = set()

    if total_candidates > 0:
        # Govern I/O thread concurrency purely from host CPU count (zero invented hard caps).
        io_workers = max(1, min(total_candidates, os.cpu_count() or 4))
        processed = 0
        with ThreadPoolExecutor(max_workers=io_workers) as pool:
            results_iter = pool.map(
                lambda item: _process_single_session(
                    item[0],
                    item[1],
                    item[2],
                    resolved_root=resolved_root,
                    needle_lower=needle_lower,
                    cached_entries=cached_entries,
                    deadline=deadline,
                ),
                work_items,
            )
            for cache_key, scanned_file, matched, cache_hit, session_prompts, new_entry in results_iter:
                processed += 1
                if cache_key is not None:
                    seen_keys.add(cache_key)
                if scanned_file:
                    files_scanned += 1
                    if cache_hit:
                        cache_hits += 1
                    if matched:
                        matching_sessions += 1
                        prompts.extend(session_prompts)
                    else:
                        skipped_other_repo_sessions += 1
                    if cache_key is not None and new_entry is not None and (
                        not cache_hit or cached_entries.get(cache_key) != new_entry
                    ):
                        updated_entries[cache_key] = new_entry
                        cache_dirty = True
                if total_candidates >= _PROGRESS_INTERVAL and processed % _PROGRESS_INTERVAL == 0:
                    print(
                        f"[recover-intent] scanned {processed}/{total_candidates} sessions "
                        f"({matching_sessions} matched, {cache_hits} cached)...",
                        file=sys.stderr,
                    )

        print(
            f"[recover-intent] scanned {total_candidates}/{total_candidates} sessions "
            f"({matching_sessions} matched, {cache_hits} cached)",
            file=sys.stderr,
        )

    # Prune deleted sessions only on a full unfiltered, non-timed-out scan.
    if since_mtime is None and deadline is None and scan_roots:
        active_root_keys = {f"{canonicalize_repo_path(r)}::" for r in scan_roots}
        pruned_entries: dict[str, dict[str, Any]] = {}
        for k, v in updated_entries.items():
            if any(k.startswith(rk) for rk in active_root_keys) and k not in seen_keys:
                cache_dirty = True
                continue
            pruned_entries[k] = v
        updated_entries = pruned_entries

    if cache_dirty or (not index_path.is_file() and files_scanned > 0):
        _save_harvest_index(resolved_root, index_path, updated_entries)

    return HarvesterScanResult(
        harness="antigravity",
        prompts=tuple(prompts),
        files_scanned=files_scanned,
        matching_sessions=matching_sessions,
        skipped_other_repo_sessions=skipped_other_repo_sessions,
        roots_scanned=tuple(r.as_posix() for r in scan_roots),
    )


HARVESTER_SPEC = HarvesterSpec(
    name="antigravity",
    description="Harvest repo-scoped human prompts from Antigravity brain transcripts.",
    harvest_fn=harvest_antigravity,
    aliases=("ag",),
    priority=10,
)
