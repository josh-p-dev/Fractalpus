"""Tier-1 Tool-Scoped Scar Hint PreToolUse Cell (Epic CS #8375 / Issue #8378).

Pure Python 3.10+ stdlib only, zero PYTHONPATH required (`python -I` safe),
zero top-level `fractalpus.*` imports, LF line endings.

Locklessly reads the local scar index (with mtime+size in-process caching) and
emits a <=400-char advisory hint at most once per `(session, scar_id)` ONLY
when a tool call targets a previously scarred file path or command pattern.
Fast path returns `{}` in <1ms on misses, missing/malformed indexes, or
debounced repeats. Completely fail-open.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

_MAX_HINT_CHARS = 400
_ENV_SCAR_INDEX = "FRACTALPUS_SCAR_INDEX_PATH"
_DEFAULT_INDEX_REL_PATHS = (
    (".ops", "scars.json"),
    (".ops", "scar_index.json"),
)
_PATH_KEYS = ("file_path", "path", "Path", "TargetFile", "file", "target", "AbsolutePath")
_CMD_KEYS = ("CommandLine", "command", "command_line", "cmd", "script")
_SESSION_KEYS = ("session_id", "sessionId", "conversation_id", "conversationId")

# Cache: str(path) -> (mtime_ns, size, normalized_entries)
_INDEX_CACHE: dict[str, tuple[int, int, list[dict[str, Any]]]] = {}
# Debounce: (session_id, scar_id)
_EMITTED_SCARS: set[tuple[str, str]] = set()


def reset_debounce_state() -> None:
    """Clear in-process debounce state (intended for tests)."""
    _EMITTED_SCARS.clear()


def reset_index_cache() -> None:
    """Clear in-process scar index cache (intended for tests)."""
    _INDEX_CACHE.clear()


def _extract_tool_input(payload: dict[str, Any], event: Any | None) -> dict[str, Any]:
    if event is not None:
        ev_input = getattr(event, "tool_input", None)
        if isinstance(ev_input, dict):
            return ev_input
    for key in ("tool_input", "input", "parameters", "args"):
        val = payload.get(key)
        if isinstance(val, dict):
            return val
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        args = tool_call.get("args")
        if isinstance(args, dict):
            return args
    return {}


def _extract_session_id(payload: dict[str, Any], event: Any | None) -> str:
    if event is not None:
        for attr in ("session_id", "conversation_id"):
            val = getattr(event, attr, None)
            if isinstance(val, str) and val.strip():
                return val.strip()
    for key in _SESSION_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "default"


def _extract_targets(tool_input: dict[str, Any]) -> tuple[list[str], str]:
    paths: list[str] = []
    for key in _PATH_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            norm = val.strip().replace("\\", "/").lower()
            if norm not in paths:
                paths.append(norm)
    cmd = ""
    for key in _CMD_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            cmd = val.strip()
            break
    return paths, cmd


def _resolve_index_path(
    payload: dict[str, Any],
    event: Any | None,
    explicit_path: str | Path | None,
) -> Path | None:
    if explicit_path is not None:
        p = Path(explicit_path)
        return p if p.is_file() else None

    env_val = os.environ.get(_ENV_SCAR_INDEX, "").strip()
    if env_val:
        p = Path(env_val)
        return p if p.is_file() else None

    candidates: list[Path] = []
    for source in (payload, event):
        if source is None:
            continue
        if isinstance(source, dict):
            for key in ("cwd", "workspace_root", "repo_root"):
                val = source.get(key)
                if isinstance(val, str) and val.strip():
                    candidates.append(Path(val.strip()))
        else:
            ev_cwd = getattr(source, "cwd", "")
            if isinstance(ev_cwd, str) and ev_cwd.strip():
                candidates.append(Path(ev_cwd.strip()))
    candidates.append(Path.cwd())

    seen: set[str] = set()
    for base in candidates:
        key = str(base)
        if key in seen:
            continue
        seen.add(key)
        for rel in _DEFAULT_INDEX_REL_PATHS:
            p = base.joinpath(*rel)
            try:
                if p.is_file():
                    return p
            except OSError:
                continue
    return None


def _as_str_list(val: Any) -> list[str]:
    if isinstance(val, str) and val.strip():
        return [val.strip()]
    if isinstance(val, list):
        return [item.strip() for item in val if isinstance(item, str) and item.strip()]
    return []


def _normalize_entries(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict):
        items: Any = None
        for key in ("scars", "entries", "items"):
            if isinstance(raw.get(key), list):
                items = raw[key]
                break
        if items is None:
            return []
    elif isinstance(raw, list):
        items = raw
    else:
        return []

    out: list[dict[str, Any]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        scar_id = str(entry.get("scar_id") or entry.get("id") or "").strip()
        if not scar_id:
            continue
        hint = str(
            entry.get("hint")
            or entry.get("message")
            or entry.get("summary")
            or entry.get("lesson")
            or entry.get("fix")
            or ""
        ).strip()
        if not hint:
            continue

        raw_paths: list[str] = []
        for pk in ("paths", "file_paths", "path", "file", "target"):
            raw_paths.extend(_as_str_list(entry.get(pk)))
        norm_paths = [p.replace("\\", "/").lower() for p in raw_paths]

        raw_cmds: list[str] = []
        for ck in ("command_patterns", "commands", "pattern", "command", "match"):
            raw_cmds.extend(_as_str_list(entry.get(ck)))
        norm_cmds: list[tuple[str, re.Pattern[str] | None]] = []
        for pat in raw_cmds:
            compiled: re.Pattern[str] | None = None
            try:
                compiled = re.compile(pat, re.IGNORECASE)
            except re.error:
                compiled = None
            norm_cmds.append((pat.lower(), compiled))

        if not norm_paths and not norm_cmds:
            continue

        out.append({
            "scar_id": scar_id,
            "hint": hint,
            "paths": norm_paths,
            "cmds": norm_cmds,
        })
    return out


def _load_scar_index(index_path: Path) -> list[dict[str, Any]]:
    try:
        st = index_path.stat()
    except OSError:
        return []

    cache_key = str(index_path)
    cached = _INDEX_CACHE.get(cache_key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]

    try:
        text = index_path.read_text(encoding="utf-8-sig")
        raw = json.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return []

    entries = _normalize_entries(raw)
    _INDEX_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, entries)
    return entries


def _entry_matches(entry: dict[str, Any], paths: list[str], cmd: str) -> bool:
    if paths and entry["paths"]:
        for target in paths:
            for pat in entry["paths"]:
                if pat in target or target.endswith(pat):
                    return True
    if cmd and entry["cmds"]:
        cmd_low = cmd.lower()
        for pat_low, compiled in entry["cmds"]:
            if pat_low in cmd_low:
                return True
            if compiled is not None and compiled.search(cmd) is not None:
                return True
    return False


def _format_hint(scar_id: str, hint: str) -> str:
    prefix = f"[SCAR:{scar_id}] "
    body = " ".join(hint.splitlines()).strip()
    text = prefix + body
    if len(text) > _MAX_HINT_CHARS:
        text = text[: _MAX_HINT_CHARS - 3].rstrip() + "..."
    return text


def evaluate(
    payload: dict[str, Any],
    event: Any | None = None,
    *,
    scar_index_path: str | Path | None = None,
    state: set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Evaluate a PreToolUse payload and return a <=400-char scar hint dict or `{}`."""
    if not isinstance(payload, dict) or not payload:
        return {}

    tool_input = _extract_tool_input(payload, event)
    if not tool_input:
        return {}

    paths, cmd = _extract_targets(tool_input)
    if not paths and not cmd:
        return {}

    index_path = _resolve_index_path(payload, event, scar_index_path)
    if index_path is None:
        return {}

    entries = _load_scar_index(index_path)
    if not entries:
        return {}

    session_id = _extract_session_id(payload, event)
    emitted = state if state is not None else _EMITTED_SCARS

    for entry in entries:
        if not _entry_matches(entry, paths, cmd):
            continue
        scar_id = entry["scar_id"]
        debounce_key = (session_id, scar_id)
        if debounce_key in emitted:
            continue
        emitted.add(debounce_key)
        hint_text = _format_hint(scar_id, entry["hint"])
        return {"additionalContext": hint_text}

    return {}


def handle_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle a raw PreToolUse payload, returning `{}` when no hint applies."""
    return evaluate(payload)
