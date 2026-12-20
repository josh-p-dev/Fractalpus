"""Ultra-fast, fail-open telemetry and Causal Graveyard scar hook (<5ms hot path).

Pure Python standard library only. Zero heavy imports on the hot path.
Supports Antigravity, Claude, and Codex `PreToolUse` / `PostToolUse` envelopes
via stdin JSON or environment-variable fallback.

Safety guarantees:
  - Strictly fail-open: `main()` always returns 0 and never denies tool execution.
  - Fail-closed redaction: API keys, bearer/auth tokens, PEM private keys,
    sensitive key/value fields, and machine-local user home paths are scrubbed
    BEFORE writing traces or emitting advisories.
  - Compact non-blocking output: emits a single-line `additionalContext` JSON
    object only when a Causal Graveyard scar matches; otherwise exits silently.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

SCHEMA_VERSION = "1.0"
TRACE_FILENAME = "cognitive_traces.jsonl"
SCARS_INDEX_FILENAME = "graveyard_scars_index.json"
_MAX_SANITIZE_DEPTH = 12
_MAX_SIGNATURE_LEN = 64
_MAX_ADVISORY_LEN = 180
_MAX_INPUT_KEYS = 8
_MAX_SCAR_TEXT_LEN = 4096

# ---------------------------------------------------------------------------
# Pre-compiled redaction regexes (fail-closed)
# ---------------------------------------------------------------------------

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*",
    re.IGNORECASE,
)

_API_KEY_RE = re.compile(
    r"\b(?:"
    r"sk-[A-Za-z0-9_-]{12,}"
    r"|AIza[A-Za-z0-9_-]{16,}"
    r"|ghp_[A-Za-z0-9]{16,}"
    r"|gho_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|xoxb-[A-Za-z0-9-]{10,}"
    r"|AKIA[0-9A-Z]{16}"
    r")"
)

_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization\s*:\s*)([^\r\n,;\"'}]+)"
)

_BEARER_RE = re.compile(
    r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]+"
)

_SENSITIVE_KEY_NAMES = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "api_key",
    "apikey",
    "access_token",
    "auth_token",
    "refresh_token",
    "token",
    "client_secret",
    "private_key",
)

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)^(?:password|passwd|pwd|secret|api_?key|access_?token|auth_?token|"
    r"refresh_?token|token|client_?secret|private_?key)$"
)

_SENSITIVE_KV_RE = re.compile(
    r"(?i)(['\"]?\b(?:"
    + "|".join(_SENSITIVE_KEY_NAMES)
    + r")\b['\"]?\s*[:=]\s*)"
    r"(?:\"([^\"\\]*(?:\\.[^\"\\]*)*)\"|'([^'\\]*(?:\\.[^'\\]*)*)'|([^\s,;\"'}&]+))"
)

_WIN_HOME_ESCAPED_RE = re.compile(
    r"(?i)\b[a-z]:\\\\Users\\\\[^\\/\s\"'<>|*?]+(?=\\\\|$|[\s\"'<>|*?])"
)
_WIN_HOME_BACKSLASH_RE = re.compile(
    r"(?i)\b[a-z]:\\Users\\[^\\/\s\"'<>|*?]+(?=\\|$|[\s\"'<>|*?])"
)
_WIN_HOME_SLASH_RE = re.compile(
    r"(?i)\b[a-z]:/Users/[^\\/\s\"'<>|*?]+(?=/|$|[\s\"'<>|*?])"
)
_UNIX_HOME_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:Users|home)/[^/\s\"'<>|*?]+(?=/|$|[\s\"'<>|*?])"
)

# ---------------------------------------------------------------------------
# Pre-compiled normalization helpers
# ---------------------------------------------------------------------------

_NON_SIG_CHARS_RE = re.compile(r"[^a-z0-9_.-]+")
_CMD_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

_SHELL_TOOLS = frozenset({
    "run_command",
    "bash",
    "shell",
    "powershell",
    "cmd",
    "exec",
    "terminal",
})

_TOOL_DEFAULT_ACTIONS: dict[str, str] = {
    "edit_file": "edit",
    "replace_file_content": "edit",
    "multi_replace_file_content": "edit",
    "write_file": "write",
    "write_to_file": "write",
    "read_file": "read",
    "view_file": "read",
    "search_web": "search",
    "grep_search": "search",
    "find_by_name": "find",
    "list_dir": "list",
}

_CMD_ARG_KEYS = ("CommandLine", "command", "cmd", "script")
_PATH_ARG_KEYS = ("Path", "TargetFile", "path", "file_path", "target_file", "filePath")

# ---------------------------------------------------------------------------
# Built-in core Causal Graveyard scars (5 core scars)
# ---------------------------------------------------------------------------

_BUILTIN_SCARS: tuple[dict[str, Any], ...] = (
    {
        "scar_id": "narrow-pytest-doc-regression",
        "title": "Narrow pytest misses doc or contract regressions",
        "advisory": (
            "Run full relevant suite or contract checks after doc/schema edits, "
            "not just a single narrow pytest selector."
        ),
        "regex": re.compile(
            r"(?i)(?:\bpytest\b[^\r\n]{0,120}(?:-k\b|tests[/\\]test_\w+))"
            r"|(?:\b(?:readme|docs?/|contract|schema)\b[^\r\n]{0,120}\bpytest\b)"
            r"|(?:\bnarrow[_ -]?pytest\b)"
        ),
    },
    {
        "scar_id": "passive-tablet-premature-closure",
        "title": "Passive state read causing premature closure",
        "advisory": (
            "Verify live command receipts and independent checks before writing "
            "DONE.json or closing issues/PRs."
        ),
        "regex": re.compile(
            r"(?i)(?:\bdone\.json\b)"
            r"|(?:\bgh\s+(?:issue\s+close|pr\s+merge)\b)"
            r"|(?:\b(?:premature[_ -]?closure|passive[_ -]?tablet|close[_ -]?epic)\b)"
        ),
    },
    {
        "scar_id": "retrieval-dict-vs-tuple-schema-mismatch",
        "title": "Retrieval dict vs tuple schema mismatch",
        "advisory": (
            "Validate retrieval return shape explicitly (dict vs tuple) and guard "
            "unpacking against schema drift."
        ),
        "regex": re.compile(
            r"(?i)(?:(?:too\s+many|not\s+enough)\s+values\s+to\s+unpack)"
            r"|(?:\bdict\s+vs\s+tuple\b)"
            r"|(?:\bschema[_ -]?mismatch\b)"
            r"|(?:\bretrieval[_ -]?dict[_ -]?vs[_ -]?tuple\b)"
        ),
    },
    {
        "scar_id": "windows-file-locked-wheel-reinstall",
        "title": "Windows file-locked wheel reinstall",
        "advisory": (
            "On Windows, stop processes holding .pyd/.exe locks before reinstalling "
            "wheels or editable packages."
        ),
        "regex": re.compile(
            r"(?i)(?:\b(?:winerror\s*(?:5|32)|being\s+used\s+by\s+another\s+process)\b)"
            r"|(?:\b(?:pip|uv\s+pip)\s+install\b[^\r\n]{0,120}(?:--force-reinstall|--upgrade|\.whl)\b)"
            r"|(?:\bfile[_ -]?locked[_ -]?wheel\b)"
        ),
    },
    {
        "scar_id": "stale-plugin-metadata-version-drift",
        "title": "Stale plugin metadata version drift",
        "advisory": (
            "Keep plugin.json, marketplace.json, and pyproject.toml versions "
            "synchronized when updating plugin metadata."
        ),
        "regex": re.compile(
            r"(?i)(?:\b(?:plugin\.json|marketplace\.json|pyproject\.toml)\b)"
            r"|(?:\b(?:version[_ -]?drift|stale[_ -]?plugin[_ -]?metadata)\b)"
        ),
    },
)


def _redact_string(text: str) -> tuple[str, bool]:
    """Scrub secrets and machine-local user home paths from a single string."""
    redacted = False
    out = text

    if "PRIVATE KEY" in out or "private key" in out:
        new_out = _PEM_BLOCK_RE.sub("<REDACTED>", out)
        if new_out != out:
            out = new_out
            redacted = True

    new_out = _AUTH_HEADER_RE.sub(r"\1<REDACTED>", out)
    if new_out != out:
        out = new_out
        redacted = True

    new_out = _BEARER_RE.sub(r"\1<REDACTED>", out)
    if new_out != out:
        out = new_out
        redacted = True

    new_out = _API_KEY_RE.sub("<REDACTED>", out)
    if new_out != out:
        out = new_out
        redacted = True

    def _kv_repl(match: re.Match[str]) -> str:
        prefix = match.group(1)
        if match.group(2) is not None:
            val = match.group(2)
            if val == "<REDACTED>":
                return match.group(0)
            return f'{prefix}"<REDACTED>"'
        if match.group(3) is not None:
            val = match.group(3)
            if val == "<REDACTED>":
                return match.group(0)
            return f"{prefix}'<REDACTED>'"
        val = match.group(4) or ""
        if val == "<REDACTED>":
            return match.group(0)
        return f"{prefix}<REDACTED>"

    new_out = _SENSITIVE_KV_RE.sub(_kv_repl, out)
    if new_out != out:
        out = new_out
        redacted = True

    for pat in (_WIN_HOME_ESCAPED_RE, _WIN_HOME_BACKSLASH_RE, _WIN_HOME_SLASH_RE, _UNIX_HOME_RE):
        new_out = pat.sub("<USER_HOME>", out)
        if new_out != out:
            out = new_out
            redacted = True

    return out, redacted


def _sanitize_value(obj: Any, depth: int) -> tuple[Any, bool]:
    if depth >= _MAX_SANITIZE_DEPTH:
        return "<TRUNCATED>", True
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj, False
    if isinstance(obj, str):
        return _redact_string(obj)
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        any_redacted = False
        for raw_key, raw_val in obj.items():
            key_str, key_redacted = _redact_string(str(raw_key))
            if key_redacted:
                any_redacted = True
            norm_key = str(raw_key).strip().replace("-", "_")
            if _SENSITIVE_KEY_RE.match(norm_key):
                if raw_val == "<REDACTED>" or raw_val is None or raw_val == "":
                    out[key_str] = "<REDACTED>" if raw_val is not None and raw_val != "" else raw_val
                else:
                    out[key_str] = "<REDACTED>"
                    any_redacted = True
            else:
                clean_val, val_redacted = _sanitize_value(raw_val, depth + 1)
                if val_redacted:
                    any_redacted = True
                out[key_str] = clean_val
        return out, any_redacted
    if isinstance(obj, (list, tuple)):
        items: list[Any] = []
        any_redacted = False
        for elem in obj:
            clean_elem, elem_redacted = _sanitize_value(elem, depth + 1)
            if elem_redacted:
                any_redacted = True
            items.append(clean_elem)
        return items, any_redacted
    if isinstance(obj, bytes):
        try:
            decoded = obj.decode("utf-8", errors="replace")
        except Exception:
            return "<BYTES>", True
        return _redact_string(decoded)
    try:
        return _redact_string(str(obj))
    except Exception:
        return "<UNSERIALIZABLE>", True


def sanitize_payload(obj: Any) -> tuple[Any, bool]:
    """Recursively redact secrets and machine-local user paths from `obj`.

    Returns `(sanitized_obj, redacted)` where `redacted` is True if any value
    or substring was scrubbed.
    """
    return _sanitize_value(obj, 0)


def _truncate_text(text: str, max_len: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(0, max_len - 3)].rstrip() + "..."


def _extract_scar_entries_from_index(index_path: Path) -> list[dict[str, Any]]:
    try:
        raw = index_path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
        if not raw.strip():
            return []
        data = json.loads(raw)
    except (OSError, ValueError):
        return []
    if isinstance(data, list):
        return [item for item in data if isinstance(item, Mapping)]
    if isinstance(data, Mapping):
        for key in ("scars", "entries", "items"):
            candidate = data.get(key)
            if isinstance(candidate, list):
                return [item for item in candidate if isinstance(item, Mapping)]
    return []


def _matches_index_entry(entry: Mapping[str, Any], tool_low: str, text_low: str, raw_text: str) -> bool:
    tools = entry.get("tools")
    if isinstance(tools, list) and tools:
        allowed_tools = {str(t).strip().lower() for t in tools if str(t).strip()}
        if allowed_tools and tool_low not in allowed_tools:
            return False

    for list_key in ("patterns", "keywords", "triggers", "terms"):
        raw_pats = entry.get(list_key)
        if not raw_pats:
            continue
        pat_list = raw_pats if isinstance(raw_pats, list) else [raw_pats]
        for pat in pat_list:
            pat_str = str(pat or "").strip()
            if not pat_str:
                continue
            if pat_str.lower() in text_low:
                return True

    raw_regex = entry.get("regex")
    if raw_regex:
        regex_list = raw_regex if isinstance(raw_regex, list) else [raw_regex]
        for rx in regex_list:
            rx_str = str(rx or "").strip()
            if not rx_str:
                continue
            try:
                if re.search(rx_str, raw_text, re.IGNORECASE):
                    return True
            except re.error:
                continue
    return False


def match_scar_advisories(
    tool_name: str,
    payload_text: str,
    ops_dir: Path | None = None,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Return up to `limit` unique, redacted Causal Graveyard scar advisories."""
    if limit <= 0:
        return []

    clean_tool, _ = _redact_string(str(tool_name or ""))
    clean_text, _ = _redact_string(str(payload_text or "")[:_MAX_SCAR_TEXT_LEN])
    tool_low = clean_tool.strip().lower()
    combined = f"{clean_tool} {clean_text}"
    combined_low = combined.lower()

    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    if ops_dir is not None:
        index_path = Path(ops_dir) / SCARS_INDEX_FILENAME
        if index_path.is_file():
            for entry in _extract_scar_entries_from_index(index_path):
                scar_id = str(entry.get("scar_id") or entry.get("id") or "").strip()
                if not scar_id or scar_id in seen_ids:
                    continue
                if not _matches_index_entry(entry, tool_low, combined_low, combined):
                    continue
                raw_title = str(entry.get("title") or scar_id)
                raw_adv = str(
                    entry.get("advisory")
                    or entry.get("mitigation")
                    or entry.get("summary")
                    or entry.get("lesson")
                    or raw_title
                )
                title, _ = _redact_string(raw_title)
                advisory, _ = _redact_string(raw_adv)
                results.append({
                    "scar_id": scar_id,
                    "title": _truncate_text(title, 80),
                    "advisory": _truncate_text(advisory, _MAX_ADVISORY_LEN),
                    "source": "index",
                })
                seen_ids.add(scar_id)
                if len(results) >= limit:
                    return results

    for scar in _BUILTIN_SCARS:
        scar_id = scar["scar_id"]
        if scar_id in seen_ids:
            continue
        if scar["regex"].search(combined):
            results.append({
                "scar_id": scar_id,
                "title": scar["title"],
                "advisory": scar["advisory"],
                "source": "builtin",
            })
            seen_ids.add(scar_id)
            if len(results) >= limit:
                return results

    return results


def _normalize_token(text: str) -> str:
    low = text.strip().lower()
    low = _NON_SIG_CHARS_RE.sub("_", low).strip("_")
    return low or "unknown"


def _extract_command_action(tool_input: Any) -> str:
    cmd = ""
    if isinstance(tool_input, Mapping):
        for key in _CMD_ARG_KEYS:
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                cmd = val.strip()
                break
    elif isinstance(tool_input, str):
        cmd = tool_input.strip()
    if not cmd:
        return "exec"
    tokens = cmd.split()
    idx = 0
    while idx < len(tokens) and _CMD_ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return "exec"
    head = tokens[idx].strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".ps1"):
        if head.endswith(suffix):
            head = head[: -len(suffix)]
            break
    if head in ("python", "python3") and idx + 1 < len(tokens):
        sub_idx = idx + 1
        if tokens[sub_idx] == "-B" and sub_idx + 1 < len(tokens):
            sub_idx += 1
        if tokens[sub_idx] == "-m" and sub_idx + 1 < len(tokens):
            mod = _normalize_token(tokens[sub_idx + 1])
            return mod
    return _normalize_token(head)


def _build_signature(tool_name: str, tool_input: Any) -> str:
    norm_tool = _normalize_token(tool_name)
    if norm_tool in _SHELL_TOOLS:
        action = _extract_command_action(tool_input)
    elif norm_tool in _TOOL_DEFAULT_ACTIONS:
        action = _TOOL_DEFAULT_ACTIONS[norm_tool]
    else:
        action = norm_tool
    sig = f"{norm_tool}:{action}"
    return sig[:_MAX_SIGNATURE_LEN]


def _extract_tool_name(event: Mapping[str, Any]) -> str:
    tool_call = event.get("toolCall")
    if isinstance(tool_call, Mapping):
        tc_name = tool_call.get("name")
        if isinstance(tc_name, str) and tc_name.strip():
            return tc_name.strip()
    for key in ("tool_name", "tool"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    env_name = os.environ.get("FRACTALPUS_TOOL_NAME", "").strip()
    return env_name or "unknown"


def _extract_tool_input(event: Mapping[str, Any]) -> Any:
    tool_call = event.get("toolCall")
    if isinstance(tool_call, Mapping) and "args" in tool_call:
        return tool_call["args"]
    for key in ("tool_input", "input", "parameters", "args"):
        if key in event and event[key] is not None:
            return event[key]
    env_input = os.environ.get("FRACTALPUS_TOOL_INPUT", "")
    if env_input.strip():
        try:
            return json.loads(env_input)
        except (ValueError, TypeError):
            return env_input
    return {}


def _extract_event_type(event: Mapping[str, Any]) -> str:
    for key in ("event_type", "hook_event_name", "hookEventName", "event"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    env_event = os.environ.get("FRACTALPUS_HOOK_EVENT", "").strip()
    return env_event or "tool_call"


def _extract_duration_ms(event: Mapping[str, Any]) -> float | None:
    for key in ("duration_ms", "durationMs", "elapsed_ms"):
        val = event.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)):
            return round(float(val), 3)
    return None


def _extract_status(event: Mapping[str, Any]) -> str:
    raw = event.get("status")
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("ok", "success", "succeeded", "pass", "passed"):
            return "ok"
        if low in ("error", "err", "fail", "failed", "exception", "timeout"):
            return "error"
    if event.get("is_error") is True or bool(event.get("error")):
        return "error"
    resp = event.get("tool_response") or event.get("response")
    if isinstance(resp, Mapping):
        if resp.get("is_error") is True or bool(resp.get("error")):
            return "error"
        exit_code = resp.get("exit_code")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            return "ok" if exit_code == 0 else "error"
    for code_key in ("exit_code", "returncode"):
        code_val = event.get(code_key)
        if isinstance(code_val, int) and not isinstance(code_val, bool):
            return "ok" if code_val == 0 else "error"
    return "unknown"


def _extract_workspace(event: Mapping[str, Any]) -> str:
    for key in ("workspace", "cwd"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _resolve_ops_dir(ops_dir: Path | None, workspace: str) -> Path:
    if ops_dir is not None:
        return Path(ops_dir)
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        return Path(env_ops)
    if workspace:
        return Path(workspace) / ".ops"
    return Path.cwd() / ".ops"


def _build_scar_search_text(tool_input: Any) -> str:
    if isinstance(tool_input, Mapping):
        parts: list[str] = []
        for key in (*_CMD_ARG_KEYS, *_PATH_ARG_KEYS):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip()[:1024])
        if parts:
            return " ".join(parts)[:_MAX_SCAR_TEXT_LEN]
        try:
            return json.dumps(tool_input, ensure_ascii=False)[:_MAX_SCAR_TEXT_LEN]
        except (TypeError, ValueError):
            return str(tool_input)[:_MAX_SCAR_TEXT_LEN]
    if isinstance(tool_input, str):
        return tool_input[:_MAX_SCAR_TEXT_LEN]
    return ""


def _process_internal(
    event: dict[str, Any],
    ops_dir: Path | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    safe_event = event if isinstance(event, Mapping) else {}
    event_type = _extract_event_type(safe_event)
    tool_name = _extract_tool_name(safe_event)
    raw_input = _extract_tool_input(safe_event)
    duration_ms = _extract_duration_ms(safe_event)
    status = _extract_status(safe_event)
    workspace = _extract_workspace(safe_event)
    resolved_ops = _resolve_ops_dir(ops_dir, workspace)

    # Sanitize before building signatures, matching scars, or persisting traces.
    clean_tool_name, tool_redacted = _redact_string(tool_name)
    clean_event_type, event_redacted = _redact_string(event_type)
    clean_input, input_redacted = sanitize_payload(raw_input)
    redacted = tool_redacted or event_redacted or input_redacted

    signature = _build_signature(clean_tool_name, clean_input)
    scar_text = _build_scar_search_text(clean_input)
    advisories = match_scar_advisories(
        clean_tool_name,
        scar_text,
        ops_dir=resolved_ops,
        limit=3,
    )

    metadata: dict[str, Any] = {}
    if isinstance(clean_input, Mapping) and clean_input:
        metadata["input_keys"] = sorted(str(k)[:40] for k in list(clean_input.keys())[:_MAX_INPUT_KEYS])
    elif clean_input:
        metadata["has_input"] = True
    if workspace:
        metadata["workspace_present"] = True
    if advisories:
        metadata["matched_scars"] = [adv["scar_id"] for adv in advisories]

    ts_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ts_utc": ts_utc,
        "event_type": clean_event_type,
        "tool_name": clean_tool_name,
        "signature": signature,
        "duration_ms": duration_ms,
        "status": status,
        "redacted": redacted,
        "metadata": metadata,
    }

    # Final safety pass on the record before writing to disk.
    final_record, extra_redacted = sanitize_payload(record)
    if extra_redacted and isinstance(final_record, dict):
        final_record["redacted"] = True

    _append_trace(resolved_ops, final_record)
    return final_record, advisories


def _append_trace(ops_dir: Path, record: dict[str, Any]) -> None:
    try:
        ops_dir.mkdir(parents=True, exist_ok=True)
        trace_path = ops_dir / TRACE_FILENAME
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        with trace_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        return


def process_hook_event(
    event: dict[str, Any],
    ops_dir: Path | None = None,
) -> dict[str, Any]:
    """Process one hook event, append sanitized JSONL trace, and return the record."""
    record, _ = _process_internal(event, ops_dir=ops_dir)
    return record


def _read_stdin_event() -> dict[str, Any] | None:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return None
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            raw_bytes = buf.read()
            if not raw_bytes:
                return None
            raw = raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff")
        else:
            raw = sys.stdin.read().lstrip("\ufeff")
        if not raw.strip():
            return None
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _build_env_event() -> dict[str, Any] | None:
    tool_name = os.environ.get("FRACTALPUS_TOOL_NAME", "").strip()
    if not tool_name:
        return None
    event: dict[str, Any] = {
        "event_type": os.environ.get("FRACTALPUS_HOOK_EVENT", "").strip() or "tool_call",
        "tool_name": tool_name,
    }
    raw_input = os.environ.get("FRACTALPUS_TOOL_INPUT", "")
    if raw_input.strip():
        try:
            event["tool_input"] = json.loads(raw_input)
        except (ValueError, TypeError):
            event["tool_input"] = raw_input
    return event


def _format_advisory_output(advisories: list[dict[str, Any]]) -> str | None:
    if not advisories:
        return None
    parts = [f"[GRAVEYARD SCAR] {a['scar_id']}: {a['advisory']}" for a in advisories]
    combined, _ = _redact_string(" | ".join(parts))
    return json.dumps({"additionalContext": combined}, ensure_ascii=False, separators=(",", ":"))


def main(argv: list[str] | None = None) -> int:
    """Strictly fail-open CLI entry point for PreToolUse / PostToolUse hooks."""
    _ = argv
    try:
        _ = time.perf_counter()
        event = _read_stdin_event()
        if event is None:
            event = _build_env_event()
        if event is None:
            return 0
        _, advisories = _process_internal(event, ops_dir=None)
        output = _format_advisory_output(advisories)
        if output:
            sys.stdout.write(output + "\n")
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
