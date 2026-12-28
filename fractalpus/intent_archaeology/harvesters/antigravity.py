"""Drop-in local prompt harvester cell for Antigravity session transcripts.

Scans ``~/.gemini/antigravity/brain/*/.system_generated/logs/transcript*.jsonl``
(or custom roots passed for testing), strictly verifies workspace/repo_root
ownership, and extracts ONLY direct human user turns.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import re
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


def _select_transcript_files(brain_root: Path) -> list[tuple[str, Path, Path]]:
    """Find ``(session_id, session_dir, transcript_path)`` preferring full transcripts."""
    if not brain_root.is_dir():
        return []
    found: list[tuple[str, Path, Path]] = []
    for session_dir in sorted(p for p in brain_root.iterdir() if p.is_dir()):
        logs_dir = session_dir / ".system_generated" / "logs"
        if not logs_dir.is_dir():
            continue
        full_t = logs_dir / "transcript_full.jsonl"
        compact_t = logs_dir / "transcript.jsonl"
        if full_t.is_file():
            found.append((session_dir.name, session_dir, full_t))
        elif compact_t.is_file():
            found.append((session_dir.name, session_dir, compact_t))
        else:
            extra = sorted(logs_dir.glob("transcript*.jsonl"))
            if extra:
                found.append((session_dir.name, session_dir, extra[0]))
    return found


def harvest_antigravity(
    repo_root: str | Path,
    *,
    roots: Sequence[Path] | None = None,
) -> HarvesterScanResult:
    """Harvest repo-scoped human prompts from Antigravity brain transcript JSONLs."""
    resolved_root = Path(repo_root).resolve()
    scan_roots = [Path(r).expanduser() for r in (roots if roots is not None else default_antigravity_roots())]

    prompts: list[HarvestedPromptV1] = []
    files_scanned = 0
    matching_sessions = 0
    skipped_other_repo_sessions = 0

    for root_dir in scan_roots:
        for session_id, session_dir, transcript_path in _select_transcript_files(root_dir):
            files_scanned += 1
            try:
                mtime = transcript_path.stat().st_mtime
                lines = transcript_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
            except OSError:
                continue

            records: list[dict[str, Any]] = []
            workspace_candidates: list[str] = _read_session_sidecar_paths(session_dir)
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    records.append(obj)
                    if _is_authoritative_workspace_record(obj):
                        workspace_candidates.extend(_extract_workspace_paths_from_record(obj, allow_text_scan=True))

            # Authoritative session ownership: at least one workspace matches AND no conflicting foreign workspace
            if (
                not workspace_candidates
                or not any(path_belongs_to_repo(cand, resolved_root) for cand in workspace_candidates)
                or any(not path_belongs_to_repo(cand, resolved_root) for cand in workspace_candidates)
            ):
                skipped_other_repo_sessions += 1
                continue

            matching_sessions += 1
            for rec in records:
                if not _is_direct_human_turn(rec):
                    continue
                # Reject turn if per-record workspace metadata conflicts with target repo
                rec_paths = _extract_workspace_paths_from_record(rec, allow_text_scan=False)
                if rec_paths and any(not path_belongs_to_repo(p, resolved_root) for p in rec_paths):
                    continue
                raw_payload = rec.get("content")
                if raw_payload is None:
                    raw_payload = rec.get("text")
                if raw_payload is None and isinstance(rec.get("message"), Mapping):
                    raw_payload = rec["message"].get("content")
                elif raw_payload is None and isinstance(rec.get("message"), str):
                    raw_payload = rec.get("message")

                raw_text = _extract_content_text(raw_payload)
                cleaned = _clean_user_text(raw_text)
                if not cleaned or is_automated_or_boilerplate_prompt(cleaned):
                    continue

                ts = normalize_timestamp_utc(
                    rec.get("timestamp") or rec.get("timestamp_utc") or rec.get("created_at") or rec.get("time"),
                    fallback_mtime=mtime,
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
                        source_file=transcript_path.as_posix(),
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
