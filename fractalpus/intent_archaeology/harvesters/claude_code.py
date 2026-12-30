"""Drop-in local prompt harvester cell for Claude Code session transcripts.

Scans ``~/.claude/projects/<encoded-repo-slug>/*.jsonl`` (or custom roots
passed for testing), strictly verifies ``cwd``/workspace ownership against
``repo_root``, and extracts ONLY direct human user turns (excluding tool
results and assistant turns).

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
    canonicalize_repo_path,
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

_LOCAL_CMD_NOISE_RE = re.compile(
    r"<(?:local-command-stdout|local-command-caveat|command-name|command-message)>.*?</(?:local-command-stdout|local-command-caveat|command-name|command-message)>",
    re.DOTALL | re.IGNORECASE,
)


def default_claude_roots() -> list[Path]:
    env_root = os.environ.get("CLAUDE_PROJECTS_ROOT", "").strip()
    if env_root:
        return [Path(env_root).expanduser()]
    return [Path.home() / ".claude" / "projects"]


def encode_claude_project_slug(repo_root: str | Path) -> str:
    """Encode a repo path into Claude Code's ``~/.claude/projects/<slug>`` style."""
    norm = str(Path(repo_root).resolve()).replace("\\", "/")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", norm).strip("-")
    return slug.lower()


def _extract_claude_user_text(rec: Mapping[str, Any]) -> str | None:
    """Return human text for a direct Claude Code user turn, or None for non-user/tool turns."""
    if rec.get("isMeta") is True or rec.get("is_meta") is True:
        return None

    rec_type = str(rec.get("type") or "").strip().lower()
    if rec_type in ("assistant", "system", "summary", "progress", "file-history-snapshot", "tool_result"):
        return None

    message = rec.get("message")
    if isinstance(message, Mapping):
        msg_role = str(message.get("role") or "").strip().lower()
        if msg_role and msg_role != "user":
            return None
        if not msg_role and rec_type != "user":
            return None
        content = message.get("content")
    else:
        role = str(rec.get("role") or "").strip().lower()
        if rec_type != "user" and role != "user":
            return None
        content = rec.get("content") if rec.get("content") is not None else rec.get("text")

    if isinstance(content, str):
        cleaned = _LOCAL_CMD_NOISE_RE.sub("", content).strip()
        return cleaned or None

    if isinstance(content, list):
        text_parts: list[str] = []
        has_tool_result = False
        for item in content:
            if isinstance(item, str):
                if item.strip():
                    text_parts.append(item.strip())
            elif isinstance(item, Mapping):
                kind = str(item.get("type") or "").strip().lower()
                if kind == "tool_result":
                    has_tool_result = True
                    continue
                if kind in ("tool_use", "thinking", "server_tool_use"):
                    continue
                if kind in ("text", "input_text", ""):
                    val = item.get("text")
                    if isinstance(val, str) and val.strip():
                        text_parts.append(val.strip())
        if not text_parts:
            return None
        if has_tool_result and not text_parts:
            return None
        joined = _LOCAL_CMD_NOISE_RE.sub("", "\n".join(text_parts)).strip()
        return joined or None

    return None


def _is_absolute_workspace_path(raw: str) -> bool:
    cleaned = raw.strip().strip("\"'")
    if not cleaned:
        return False
    return Path(cleaned).is_absolute() or bool(re.match(r"^[A-Za-z]:[\\/]", cleaned))


def _session_cwds(records: Sequence[Mapping[str, Any]]) -> list[str]:
    cwds: list[str] = []
    for rec in records:
        for key in ("cwd", "projectPath", "project_path", "repo_root", "workspace", "workspace_root"):
            val = rec.get(key)
            if isinstance(val, str) and _is_absolute_workspace_path(val):
                cwds.append(val.strip())
    return cwds


def _dir_slug_matches_repo(jsonl_path: Path, repo_root: Path) -> bool:
    parent_slug = re.sub(r"[^a-z0-9]+", "-", jsonl_path.parent.name.lower()).strip("-")
    expected = encode_claude_project_slug(repo_root)
    if not parent_slug or not expected:
        return False
    if parent_slug == expected:
        return True
    # Also allow matching canonicalized lowercased repo string
    canon = re.sub(r"[^a-z0-9]+", "-", canonicalize_repo_path(repo_root)).strip("-")
    return parent_slug == canon


def _parse_claude_jsonl_file(
    jsonl_path: Path,
    resolved_root: Path,
    *,
    mtime_ns: int,
    size: int,
    mtime: float,
) -> CachedFileEntry | None:
    """Stream-parse one Claude Code JSONL transcript file."""
    records: list[dict[str, Any]] = []
    try:
        with jsonl_path.open("r", encoding="utf-8-sig", errors="replace") as fh:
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
        return None

    cwds = _session_cwds(records)
    # Require authoritative absolute cwd/projectPath metadata (reject ambiguous slug-only sessions
    # and sessions belonging to foreign workspaces).
    if not cwds or not any(path_belongs_to_repo(c, resolved_root) for c in cwds):
        return CachedFileEntry(
            mtime_ns=mtime_ns,
            size=size,
            matched=False,
            matching_sessions=0,
            skipped_sessions=1,
            prompts=(),
        )

    session_id = str(
        next(
            (r.get("sessionId") or r.get("session_id") for r in records if r.get("sessionId") or r.get("session_id")),
            "",
        )
        or jsonl_path.stem
    )

    session_has_foreign_cwd = any(not path_belongs_to_repo(c, resolved_root) for c in cwds)
    found: list[HarvestedPromptV1] = []
    for rec in records:
        rec_cwds = _session_cwds([rec])
        if rec_cwds:
            if any(not path_belongs_to_repo(c, resolved_root) for c in rec_cwds):
                continue
        elif session_has_foreign_cwd:
            # In a mixed-workspace session, skip turns lacking explicit target cwd.
            continue
        text = _extract_claude_user_text(rec)
        if not text or is_automated_or_boilerplate_prompt(text):
            continue
        ts = normalize_timestamp_utc(
            rec.get("timestamp") or rec.get("timestamp_utc") or rec.get("createdAt"),
            fallback_mtime=mtime,
        )
        pid = make_prompt_id("claude_code", session_id, ts, text)
        found.append(
            HarvestedPromptV1(
                prompt_id=pid,
                source_harness="claude_code",
                session_id=session_id,
                timestamp_utc=ts,
                text=text,
                char_len=len(text),
                redactions_applied=0,
                repo_root=resolved_root.as_posix(),
                source_file=jsonl_path.as_posix(),
            )
        )

    return CachedFileEntry(
        mtime_ns=mtime_ns,
        size=size,
        matched=True,
        matching_sessions=1,
        skipped_sessions=0,
        prompts=tuple(found),
    )


def harvest_claude_code(
    repo_root: str | Path,
    *,
    roots: Sequence[Path] | None = None,
    use_cache: bool = True,
    cache_path: Path | None = None,
) -> HarvesterScanResult:
    """Harvest repo-scoped human prompts from Claude Code project session JSONLs."""
    resolved_root = Path(repo_root).resolve()
    scan_roots = [Path(r).expanduser() for r in (roots if roots is not None else default_claude_roots())]

    effective_cache_path = resolve_cache_path(
        resolved_root,
        "claude_code",
        use_cache=use_cache,
        cache_path=cache_path,
        custom_roots=roots,
    )
    cache_entries = load_index_cache(
        effective_cache_path,
        harness="claude_code",
        resolved_repo_root=resolved_root,
    )

    # Collect all candidate JSONL files in deterministic sorted order first.
    candidates: list[tuple[Path, str, int, int, float]] = []
    for root_dir in scan_roots:
        if not root_dir.is_dir():
            continue
        for jsonl_path in sorted(root_dir.rglob("*.jsonl")):
            if not jsonl_path.is_file():
                continue
            try:
                st = jsonl_path.stat()
            except OSError:
                continue
            candidates.append((jsonl_path, canonical_file_key(jsonl_path), st.st_mtime_ns, st.st_size, st.st_mtime))

    # Partition into cache hits vs cache misses.
    results_by_index: list[CachedFileEntry | None] = [None] * len(candidates)
    misses: list[tuple[int, Path, str, int, int, float]] = []
    live_keys: set[str] = set()
    progress = HarvesterProgressReporter("claude_code", len(candidates))

    for idx, (jsonl_path, fkey, mtime_ns, size, mtime) in enumerate(candidates):
        live_keys.add(fkey)
        cached = cache_entries.get(fkey)
        if cached is not None and cached.mtime_ns == mtime_ns and cached.size == size:
            results_by_index[idx] = cached
            progress.record(is_hit=True, matched=cached.matched)
        else:
            misses.append((idx, jsonl_path, fkey, mtime_ns, size, mtime))

    # Parse cache misses concurrently (default OS thread count; zero invented caps).
    cache_dirty = False
    if len(misses) == 1:
        idx, jsonl_path, fkey, mtime_ns, size, mtime = misses[0]
        entry = _parse_claude_jsonl_file(
            jsonl_path,
            resolved_root,
            mtime_ns=mtime_ns,
            size=size,
            mtime=mtime,
        )
        results_by_index[idx] = entry
        if entry is not None:
            cache_entries[fkey] = entry
            cache_dirty = True
            progress.record(is_hit=False, matched=entry.matched)
        else:
            progress.record(is_hit=False, matched=False)
    elif len(misses) > 1:
        with ThreadPoolExecutor() as executor:
            futures = [
                (
                    idx,
                    fkey,
                    executor.submit(
                        _parse_claude_jsonl_file,
                        jsonl_path,
                        resolved_root,
                        mtime_ns=mtime_ns,
                        size=size,
                        mtime=mtime,
                    ),
                )
                for idx, jsonl_path, fkey, mtime_ns, size, mtime in misses
            ]
            for idx, fkey, fut in futures:
                entry = fut.result()
                results_by_index[idx] = entry
                if entry is not None:
                    cache_entries[fkey] = entry
                    cache_dirty = True
                    progress.record(is_hit=False, matched=entry.matched)
                else:
                    progress.record(is_hit=False, matched=False)

    progress.finish()

    # Save updated cache if any miss occurred or stale entries need pruning.
    has_stale = any(k not in live_keys and not Path(k).is_file() for k in cache_entries)
    if effective_cache_path is not None and (cache_dirty or has_stale):
        save_index_cache(
            effective_cache_path,
            cache_entries,
            harness="claude_code",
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
        harness="claude_code",
        prompts=tuple(prompts),
        files_scanned=len(candidates),
        matching_sessions=matching_sessions,
        skipped_other_repo_sessions=skipped_other_repo_sessions,
        roots_scanned=tuple(r.as_posix() for r in scan_roots),
    )


HARVESTER_SPEC = HarvesterSpec(
    name="claude_code",
    description="Harvest repo-scoped human prompts from Claude Code project JSONL logs.",
    harvest_fn=harvest_claude_code,
    aliases=("claude", "claude-code"),
    priority=20,
)
