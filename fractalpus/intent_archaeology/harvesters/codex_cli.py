"""Drop-in local prompt harvester cell for Codex CLI sessions and history.

Scans ``~/.codex/sessions/**/*.jsonl`` and ``~/.codex/history.jsonl`` (or
custom roots passed for testing), strictly verifies workspace ``cwd`` matches
``repo_root``, and extracts ONLY direct human user turns.

Uses an incremental ``(mtime_ns, size)`` index cache and parallel cache-miss
parsing via ``ThreadPoolExecutor`` for fast rescans on large developer machines.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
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
from fractalpus.intent_archaeology.harvesters._index_cache import (
    CachedFileEntry,
    HarvesterProgressReporter,
    canonical_file_key,
    load_index_cache,
    resolve_cache_path,
    save_index_cache,
)

_ENV_CONTEXT_CWD_RE = re.compile(r"<cwd>\s*([^<\r\n]+?)\s*</cwd>", re.IGNORECASE)
_INJECTED_CONTEXT_PREFIXES: tuple[str, ...] = (
    "<environment_context>",
    "# AGENTS.md instructions",
    "<INSTRUCTIONS>",
    "<permissions instructions>",
)


def default_codex_roots() -> list[Path]:
    env_root = os.environ.get("CODEX_HOME", "").strip()
    if env_root:
        return [Path(env_root).expanduser()]
    return [Path.home() / ".codex"]


def _extract_codex_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, Mapping):
                kind = str(item.get("type") or "").strip().lower()
                if kind in ("output_text", "tool_result", "function_call", "function_call_output", "reasoning"):
                    continue
                if kind in ("input_text", "text", ""):
                    val = item.get("text") or item.get("content")
                    if isinstance(val, str) and val.strip():
                        parts.append(val.strip())
        return "\n".join(parts).strip()
    return ""


def _is_injected_codex_context(text: str) -> bool:
    stripped = text.strip()
    return any(stripped.startswith(prefix) for prefix in _INJECTED_CONTEXT_PREFIXES)


def _is_absolute_workspace_path(raw: str) -> bool:
    cleaned = raw.strip().strip("\"'")
    if not cleaned:
        return False
    return Path(cleaned).is_absolute() or bool(re.match(r"^[A-Za-z]:[\\/]", cleaned))


def _extract_session_cwds(records: Sequence[Mapping[str, Any]]) -> list[str]:
    """Extract authoritative session cwd ONLY from ``session_meta`` / ``turn_context`` records.

    NEVER trusts ``<cwd>`` tags or paths quoted inside user or assistant message text.
    """
    cwds: list[str] = []
    for rec in records:
        rec_type = str(rec.get("type") or "").strip().lower()
        if rec_type in ("session_meta", "turn_context", "metadata"):
            for key in ("cwd", "workspace", "workspace_root", "repo_root"):
                val = rec.get(key)
                if isinstance(val, str) and _is_absolute_workspace_path(val):
                    cwds.append(val.strip())
            payload = rec.get("payload")
            if isinstance(payload, Mapping):
                for key in ("cwd", "workspace", "workspace_root", "repo_root"):
                    val = payload.get(key)
                    if isinstance(val, str) and _is_absolute_workspace_path(val):
                        cwds.append(val.strip())
    return cwds


def _extract_session_user_turn(rec: Mapping[str, Any]) -> str | None:
    rec_type = str(rec.get("type") or "").strip().lower()
    payload = rec.get("payload") if isinstance(rec.get("payload"), Mapping) else None

    # Modern Codex rollout schema: event_msg/user_message
    if rec_type == "event_msg" and payload is not None:
        if str(payload.get("type") or "").strip().lower() == "user_message":
            msg = payload.get("message") or payload.get("text")
            if isinstance(msg, str) and msg.strip() and not _is_injected_codex_context(msg):
                return msg.strip()
        return None

    # Modern Codex rollout schema: response_item/message with role=user
    if rec_type == "response_item" and payload is not None:
        if str(payload.get("type") or "").strip().lower() != "message":
            return None
        if str(payload.get("role") or "").strip().lower() != "user":
            return None
        text = _extract_codex_content_text(payload.get("content"))
        if not text or _is_injected_codex_context(text):
            return None
        return text

    # Flat message format fallback
    role = str(rec.get("role") or "").strip().lower()
    if role == "user":
        text = _extract_codex_content_text(rec.get("content") or rec.get("text") or rec.get("message"))
        if not text or _is_injected_codex_context(text):
            return None
        return text

    return None


def _harvest_codex_session_file(
    session_file: Path,
    resolved_root: Path,
) -> tuple[bool, list[HarvestedPromptV1]]:
    records: list[dict[str, Any]] = []
    try:
        mtime = session_file.stat().st_mtime
        with session_file.open("r", encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    records.append(obj)
    except OSError:
        return False, []

    cwds = _extract_session_cwds(records)
    if not cwds or not any(path_belongs_to_repo(c, resolved_root) for c in cwds):
        return False, []

    session_id = session_file.stem
    for rec in records:
        if str(rec.get("type") or "").lower() == "session_meta" and isinstance(rec.get("payload"), Mapping):
            sid = rec["payload"].get("id")
            if isinstance(sid, str) and sid.strip():
                session_id = sid.strip()
                break

    found: list[HarvestedPromptV1] = []
    # Track current active turn_context cwd and deduplicate ONLY equivalent event representations
    # (same timestamp + same text, or adjacent response_item/event_msg pair) — NEVER collapse A -> B -> A!
    active_cwd: str | None = cwds[0]
    last_emitted_sig: tuple[str, str] | None = None
    emitted_ts_text: set[tuple[str, str]] = set()
    for rec in records:
        rec_type = str(rec.get("type") or "").strip().lower()
        if rec_type in ("session_meta", "turn_context"):
            payload = rec.get("payload")
            if isinstance(payload, Mapping):
                new_cwd = payload.get("cwd") or payload.get("workspace")
                if isinstance(new_cwd, str) and _is_absolute_workspace_path(new_cwd):
                    active_cwd = new_cwd.strip()
            continue

        if active_cwd is not None and not path_belongs_to_repo(active_cwd, resolved_root):
            continue

        text = _extract_session_user_turn(rec)
        if not text or is_automated_or_boilerplate_prompt(text):
            continue

        ts = normalize_timestamp_utc(
            rec.get("timestamp") or rec.get("timestamp_utc") or rec.get("ts"),
            fallback_mtime=mtime,
        )
        norm_text = " ".join(text.split())
        ts_sig = (ts, norm_text)
        # Skip only if identical timestamp+text OR immediately adjacent mirror of response_item <-> event_msg
        if ts_sig in emitted_ts_text:
            continue
        if (
            last_emitted_sig is not None
            and last_emitted_sig[1] == norm_text
            and last_emitted_sig[0] != rec_type
        ):
            continue
        emitted_ts_text.add(ts_sig)
        last_emitted_sig = (rec_type, norm_text)

        pid = make_prompt_id("codex_cli", session_id, ts, text)
        found.append(
            HarvestedPromptV1(
                prompt_id=pid,
                source_harness="codex_cli",
                session_id=session_id,
                timestamp_utc=ts,
                text=text,
                char_len=len(text),
                redactions_applied=0,
                repo_root=resolved_root.as_posix(),
                source_file=session_file.as_posix(),
            )
        )

    return True, found


def _harvest_codex_history_file(
    history_file: Path,
    resolved_root: Path,
) -> tuple[int, int, list[HarvestedPromptV1]]:
    """Harvest entries from ``~/.codex/history.jsonl`` strictly scoped to ``resolved_root``."""
    found: list[HarvestedPromptV1] = []
    matched_sessions: set[str] = set()
    skipped_sessions: set[str] = set()

    try:
        mtime = history_file.stat().st_mtime
        with history_file.open("r", encoding="utf-8-sig", errors="replace") as fh:
            for idx, line in enumerate(fh):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    rec = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue

                cwd = rec.get("cwd") or rec.get("workspace") or rec.get("repo_root") or rec.get("project")
                sid = str(rec.get("session_id") or rec.get("sessionId") or f"history-{idx}")
                if not isinstance(cwd, str) or not path_belongs_to_repo(cwd, resolved_root):
                    skipped_sessions.add(sid)
                    continue

                text = str(rec.get("text") or rec.get("prompt") or rec.get("message") or "").strip()
                if not text or _is_injected_codex_context(text) or is_automated_or_boilerplate_prompt(text):
                    continue

                matched_sessions.add(sid)
                ts = normalize_timestamp_utc(
                    rec.get("ts") or rec.get("timestamp") or rec.get("timestamp_utc"),
                    fallback_mtime=mtime,
                )
                pid = make_prompt_id("codex_cli", sid, ts, text)
                found.append(
                    HarvestedPromptV1(
                        prompt_id=pid,
                        source_harness="codex_cli",
                        session_id=sid,
                        timestamp_utc=ts,
                        text=text,
                        char_len=len(text),
                        redactions_applied=0,
                        repo_root=resolved_root.as_posix(),
                        source_file=history_file.as_posix(),
                    )
                )
    except OSError:
        return 0, 0, []

    return len(matched_sessions), len(skipped_sessions), found


def _parse_codex_candidate(
    kind: str,
    file_path: Path,
    resolved_root: Path,
    *,
    mtime_ns: int,
    size: int,
) -> CachedFileEntry:
    if kind == "history":
        m_cnt, s_cnt, h_prompts = _harvest_codex_history_file(file_path, resolved_root)
        return CachedFileEntry(
            mtime_ns=mtime_ns,
            size=size,
            matched=m_cnt > 0,
            matching_sessions=m_cnt,
            skipped_sessions=s_cnt,
            prompts=tuple(h_prompts),
        )
    matched, found = _harvest_codex_session_file(file_path, resolved_root)
    return CachedFileEntry(
        mtime_ns=mtime_ns,
        size=size,
        matched=matched,
        matching_sessions=1 if matched else 0,
        skipped_sessions=0 if matched else 1,
        prompts=tuple(found),
    )


def harvest_codex_cli(
    repo_root: str | Path,
    *,
    roots: Sequence[Path] | None = None,
    use_cache: bool = True,
    cache_path: Path | None = None,
) -> HarvesterScanResult:
    """Harvest repo-scoped human prompts from Codex CLI sessions and history."""
    resolved_root = Path(repo_root).resolve()
    scan_roots = [Path(r).expanduser() for r in (roots if roots is not None else default_codex_roots())]

    effective_cache_path = resolve_cache_path(
        resolved_root,
        "codex_cli",
        use_cache=use_cache,
        cache_path=cache_path,
        custom_roots=roots,
    )
    cache_entries = load_index_cache(
        effective_cache_path,
        harness="codex_cli",
        resolved_repo_root=resolved_root,
    )

    # Collect all candidate files in deterministic sorted order first.
    candidates: list[tuple[str, Path, str, int, int]] = []
    for root_dir in scan_roots:
        if not root_dir.is_dir():
            continue

        sessions_dir = root_dir / "sessions"
        if sessions_dir.is_dir():
            for session_file in sorted(sessions_dir.rglob("*.jsonl")):
                if not session_file.is_file():
                    continue
                try:
                    st = session_file.stat()
                except OSError:
                    continue
                candidates.append(("session", session_file, canonical_file_key(session_file), st.st_mtime_ns, st.st_size))

        history_file = root_dir / "history.jsonl"
        if history_file.is_file():
            try:
                st = history_file.stat()
            except OSError:
                continue
            candidates.append(("history", history_file, canonical_file_key(history_file), st.st_mtime_ns, st.st_size))

    # Partition into cache hits vs cache misses.
    results_by_index: list[CachedFileEntry | None] = [None] * len(candidates)
    misses: list[tuple[int, str, Path, str, int, int]] = []
    live_keys: set[str] = set()
    progress = HarvesterProgressReporter("codex_cli", len(candidates))

    for idx, (kind, file_path, fkey, mtime_ns, size) in enumerate(candidates):
        live_keys.add(fkey)
        cached = cache_entries.get(fkey)
        if cached is not None and cached.mtime_ns == mtime_ns and cached.size == size:
            results_by_index[idx] = cached
            progress.record(is_hit=True, matched=cached.matched)
        else:
            misses.append((idx, kind, file_path, fkey, mtime_ns, size))

    # Parse cache misses concurrently (default OS thread count; zero invented caps).
    cache_dirty = False
    if len(misses) == 1:
        idx, kind, file_path, fkey, mtime_ns, size = misses[0]
        entry = _parse_codex_candidate(kind, file_path, resolved_root, mtime_ns=mtime_ns, size=size)
        results_by_index[idx] = entry
        cache_entries[fkey] = entry
        cache_dirty = True
        progress.record(is_hit=False, matched=entry.matched)
    elif len(misses) > 1:
        with ThreadPoolExecutor() as executor:
            futures = [
                (
                    idx,
                    fkey,
                    executor.submit(
                        _parse_codex_candidate,
                        kind,
                        file_path,
                        resolved_root,
                        mtime_ns=mtime_ns,
                        size=size,
                    ),
                )
                for idx, kind, file_path, fkey, mtime_ns, size in misses
            ]
            for idx, fkey, fut in futures:
                entry = fut.result()
                results_by_index[idx] = entry
                cache_entries[fkey] = entry
                cache_dirty = True
                progress.record(is_hit=False, matched=entry.matched)

    progress.finish()

    # Save updated cache if any miss occurred or stale entries need pruning.
    has_stale = any(k not in live_keys and not Path(k).is_file() for k in cache_entries)
    if effective_cache_path is not None and (cache_dirty or has_stale):
        save_index_cache(
            effective_cache_path,
            cache_entries,
            harness="codex_cli",
            resolved_repo_root=resolved_root,
            live_keys=live_keys,
        )

    # Assemble deterministic output in sorted file order.
    prompts: list[HarvestedPromptV1] = []
    matching_sessions = 0
    skipped_other_repo_sessions = 0
    for entry in results_by_index:
        if entry is None:
            continue
        matching_sessions += entry.matching_sessions
        skipped_other_repo_sessions += entry.skipped_sessions
        if entry.prompts:
            prompts.extend(entry.prompts)

    return HarvesterScanResult(
        harness="codex_cli",
        prompts=tuple(prompts),
        files_scanned=len(candidates),
        matching_sessions=matching_sessions,
        skipped_other_repo_sessions=skipped_other_repo_sessions,
        roots_scanned=tuple(r.as_posix() for r in scan_roots),
    )


HARVESTER_SPEC = HarvesterSpec(
    name="codex_cli",
    description="Harvest repo-scoped human prompts from Codex CLI sessions and history.",
    harvest_fn=harvest_codex_cli,
    aliases=("codex", "codex-cli"),
    priority=30,
)
