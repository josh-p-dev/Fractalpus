"""Drop-in local prompt harvester cell for Antigravity session transcripts.

Scans ``~/.gemini/antigravity/brain/*/.system_generated/logs/transcript*.jsonl``
(or custom roots passed for testing), strictly verifies workspace/repo_root
ownership, and extracts ONLY direct human user turns.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
import json
import os
from pathlib import Path
import re
import time
from typing import Any

from fractalpus.intent_archaeology.harvesters import (
    HarvestedPromptV1,
    HarvesterScanResult,
    HarvesterSpec,
    is_automated_or_boilerplate_prompt,
    make_prompt_id,
    normalize_timestamp_utc,
    path_belongs_to_repo,
)

_USER_REQUEST_RE = re.compile(
    r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>",
    re.DOTALL | re.IGNORECASE,
)
_SYS_MSG_TAG = "SYSTEM_MESSAGE"
_STRIP_ENVELOPE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL | re.IGNORECASE),
    re.compile(f"<{_SYS_MSG_TAG}>.*?</{_SYS_MSG_TAG}>", re.DOTALL | re.IGNORECASE),
)
_ACTIVE_WORKSPACES_RE = re.compile(
    r"Active Workspaces:\s*((?:\s*-\s*[^\r\n]+\r?\n?)+)",
    re.IGNORECASE,
)
_CWD_LINE_RE = re.compile(
    r"(?:Command Working Directory|workspace_root|repo_root)\s*:\s*([^\r\n]+)",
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


def _is_authoritative_workspace_record(rec: Mapping[str, Any]) -> bool:
    role = str(rec.get("role") or rec.get("sender") or rec.get("author") or "").strip().lower()
    rec_type = str(rec.get("type") or rec.get("kind") or rec.get("event") or "").strip().lower()
    if role in ("user", "human", "assistant", "model", "tool"):
        return False
    return role in ("system", "developer", "") or rec_type in ("system", "metadata", "session_meta", "context")


def _is_absolute_workspace_path(raw: str) -> bool:
    cleaned = raw.strip().strip("\"'")
    if not cleaned:
        return False
    return Path(cleaned).is_absolute() or bool(re.match(r"^[A-Za-z]:[\\/]", cleaned))


def _extract_workspace_paths_from_record(rec: Mapping[str, Any], *, allow_text_scan: bool = False) -> list[str]:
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
        paths.extend(_extract_workspace_paths_from_record(meta, allow_text_scan=False))

    # ONLY scan system/context text for Active Workspaces / CWD — NEVER user or assistant turns!
    if allow_text_scan and _is_authoritative_workspace_record(rec):
        raw_text = _extract_content_text(rec.get("content") or rec.get("text") or rec.get("message"))
        if raw_text:
            for block in _ACTIVE_WORKSPACES_RE.findall(raw_text):
                for line in block.splitlines():
                    cleaned = line.strip().lstrip("-").strip()
                    if _is_absolute_workspace_path(cleaned):
                        paths.append(cleaned)
            for m in _CWD_LINE_RE.findall(raw_text):
                cleaned = m.strip()
                if _is_absolute_workspace_path(cleaned):
                    paths.append(cleaned)
    return paths


def _read_session_sidecar_paths(session_dir: Path) -> list[str]:
    paths: list[str] = []
    for name in ("metadata.json", "session.json", "conversation.json"):
        sidecar = session_dir / name
        if not sidecar.is_file():
            continue
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(data, Mapping):
            paths.extend(_extract_workspace_paths_from_record(data))
    return paths


def _is_direct_human_turn(rec: Mapping[str, Any]) -> bool:
    role = str(rec.get("role") or rec.get("sender") or rec.get("author") or "").strip().lower()
    rec_type = str(rec.get("type") or rec.get("kind") or rec.get("event") or "").strip().lower()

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
        "metadata",
        "session_meta",
    ):
        return False
    if rec.get("is_system") or rec.get("isSystem") or rec.get("is_tool_result"):
        return False

    if role in ("user", "human"):
        return True
    if rec_type in ("user", "human", "user_message", "user_request", "user_turn"):
        return True
    msg = rec.get("message")
    if isinstance(msg, Mapping) and str(msg.get("role") or "").strip().lower() in ("user", "human"):
        return True
    return False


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
    if any(tok in low for tok in _NON_HUMAN_ROLE_HINTS):
        if "user" not in low and "human" not in low and not any(tok in low for tok in _WORKSPACE_HINT_TOKENS):
            return False
    return True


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
    substrings, so top-level role is always evaluated via ``_is_authoritative_workspace_record``.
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
                if _is_authoritative_workspace_record(obj):
                    new_paths = _extract_workspace_paths_from_record(obj, allow_text_scan=True)
                    if new_paths and any(not path_belongs_to_repo(cand, resolved_root) for cand in new_paths):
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
    if compact_lines is not None and full_lines is not None and full_lines > compact_lines:
        return True
    return False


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
                if _is_authoritative_workspace_record(obj):
                    new_paths = _extract_workspace_paths_from_record(obj, allow_text_scan=True)
                    if new_paths and any(not path_belongs_to_repo(cand, resolved_root) for cand in new_paths):
                        return {}, set(), True
                if record_idx in check_indices:
                    rec_paths = _extract_workspace_paths_from_record(obj, allow_text_scan=False)
                    if rec_paths and any(not path_belongs_to_repo(p, resolved_root) for p in rec_paths):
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
    full_paths = _extract_workspace_paths_from_record(full_rec, allow_text_scan=False)
    if any(not path_belongs_to_repo(p, resolved_root) for p in full_paths):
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
    initial_workspace_candidates: Sequence[str],
) -> tuple[int, list[tuple[int, dict[str, Any], bool]], list[str], bool, float] | None:
    """Scan a single transcript JSONL file and return parsed metadata and human turns."""
    try:
        mtime = transcript_path.stat().st_mtime
    except OSError:
        return None

    workspace_candidates = list(initial_workspace_candidates)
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
                if _is_authoritative_workspace_record(obj):
                    new_paths = _extract_workspace_paths_from_record(obj, allow_text_scan=True)
                    if new_paths:
                        workspace_candidates.extend(new_paths)
                        if any(not path_belongs_to_repo(cand, resolved_root) for cand in new_paths):
                            foreign_workspace_found = True
                            break
                if _is_direct_human_turn(obj):
                    # Reject turn if per-record workspace metadata conflicts with target repo
                    rec_paths = _extract_workspace_paths_from_record(obj, allow_text_scan=False)
                    if rec_paths and any(not path_belongs_to_repo(p, resolved_root) for p in rec_paths):
                        continue
                    has_trunc = bool(obj.get("truncated_fields"))
                    raw_payload = _extract_raw_payload(obj)
                    needs_hydration = bool(
                        full_path is not None
                        and full_path != transcript_path
                        and (has_trunc or not _extract_content_text(raw_payload).strip())
                    )
                    human_turn_entries.append((record_idx, obj, needs_hydration))
    except OSError:
        return None
    return valid_json_records, human_turn_entries, workspace_candidates, foreign_workspace_found, mtime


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

    prompts: list[HarvestedPromptV1] = []
    files_scanned = 0
    matching_sessions = 0
    skipped_other_repo_sessions = 0

    for root_dir in scan_roots:
        if deadline is not None and time.monotonic() >= deadline:
            break
        for session_id, session_dir, transcript_path, full_path in _iter_transcript_entries(
            root_dir,
            since_mtime=since_mtime,
            newest_first=newest_first,
            deadline=deadline,
        ):
            if deadline is not None and time.monotonic() >= deadline:
                break
            files_scanned += 1
            sidecar_candidates: list[str] = _read_session_sidecar_paths(session_dir)
            if any(not path_belongs_to_repo(cand, resolved_root) for cand in sidecar_candidates):
                skipped_other_repo_sessions += 1
                continue

            active_transcript_path = transcript_path
            active_full_path = full_path
            if (
                full_path is not None
                and full_path != transcript_path
                and _should_prefer_full_over_compact(transcript_path, full_path)
            ):
                active_transcript_path = full_path
                active_full_path = None
            scan_result = _scan_transcript_file(
                active_transcript_path,
                full_path=active_full_path,
                resolved_root=resolved_root,
                initial_workspace_candidates=sidecar_candidates,
            )
            should_fallback = False
            if scan_result is None:
                if full_path is not None and full_path != transcript_path:
                    should_fallback = True
                else:
                    continue
            else:
                valid_json_records, human_turn_entries, workspace_candidates, foreign_workspace_found, mtime = scan_result
                if (
                    (valid_json_records == 0 or len(human_turn_entries) == 0 or not workspace_candidates)
                    and not foreign_workspace_found
                    and full_path is not None
                    and full_path != transcript_path
                ):
                    should_fallback = True

            # Fall back to transcript_full.jsonl if compact transcript is unreadable or yielded 0 valid JSON records / 0 human turns
            if should_fallback:
                active_transcript_path = full_path
                active_full_path = None
                fallback_result = _scan_transcript_file(
                    active_transcript_path,
                    full_path=None,
                    resolved_root=resolved_root,
                    initial_workspace_candidates=sidecar_candidates,
                )
                if fallback_result is None:
                    continue
                valid_json_records, human_turn_entries, workspace_candidates, foreign_workspace_found, mtime = fallback_result

            # Authoritative session ownership: at least one workspace matches AND no conflicting foreign workspace
            if (
                foreign_workspace_found
                or not workspace_candidates
                or not any(path_belongs_to_repo(cand, resolved_root) for cand in workspace_candidates)
                or any(not path_belongs_to_repo(cand, resolved_root) for cand in workspace_candidates)
            ):
                skipped_other_repo_sessions += 1
                continue

            hydrated_by_idx: dict[int, dict[str, Any]] = {}
            full_turn_foreign_indices: set[int] = set()
            full_mtime: float | None = None
            if active_full_path is not None and active_full_path != active_transcript_path:
                try:
                    full_mtime = active_full_path.stat().st_mtime
                except OSError:
                    skipped_other_repo_sessions += 1
                    continue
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
                        skipped_other_repo_sessions += 1
                        continue
                elif _has_foreign_authoritative_workspace(active_full_path, resolved_root):
                    skipped_other_repo_sessions += 1
                    continue

            matching_sessions += 1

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
                if not cleaned or is_automated_or_boilerplate_prompt(cleaned):
                    continue

                ts = normalize_timestamp_utc(
                    effective_rec.get("timestamp")
                    or effective_rec.get("timestamp_utc")
                    or effective_rec.get("created_at")
                    or effective_rec.get("time"),
                    fallback_mtime=effective_mtime,
                )
                pid = make_prompt_id("antigravity", session_id, ts, cleaned)
                prompts.append(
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
