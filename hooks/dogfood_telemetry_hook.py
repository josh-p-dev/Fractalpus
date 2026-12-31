"""Ultra-fast, fail-open telemetry and Causal Graveyard antibody hook (<5ms post / <25ms pre).

Pure Python standard library only. Zero heavy imports on the hot path.
Supports Antigravity, Claude, and Codex `PreToolUse` / `PostToolUse` envelopes
via stdin JSON or environment-variable fallback.

Safety guarantees:
  - Strictly fail-open: `main()` always returns 0 and never denies tool execution.
  - Fail-closed redaction: API keys, bearer/auth tokens, PEM private keys,
    sensitive key/value fields, and machine-local user home paths are scrubbed
    BEFORE writing traces, spooling friction candidates, or emitting advisories.
  - Compact non-blocking output: in `--event pre` mode, emits a single-line
    `additionalContext` JSON object when an active Causal Graveyard antibody
    matches off-cooldown, or `{}` otherwise.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time
from typing import Any

import importlib.util

try:
    from hooks._hook_envelope import (
        Harness,
        append_jsonl_locked,
        atomic_write_json,
        detect_harness,
        find_repo_root,
        read_json_file,
        read_stdin_json,
        redact_secret_text,
        resolve_ops_dir,
        safe_cid,
        sanitize_antigravity_hook_response,
    )
except ImportError:
    _env_path = Path(__file__).resolve().parent / "_hook_envelope.py"
    _env_spec = importlib.util.spec_from_file_location("hooks._hook_envelope", _env_path)
    if _env_spec is None or _env_spec.loader is None:
        raise ImportError(f"Cannot load _hook_envelope from {_env_path}")
    _env_mod = importlib.util.module_from_spec(_env_spec)
    sys.modules.setdefault("hooks._hook_envelope", _env_mod)
    _env_spec.loader.exec_module(_env_mod)
    Harness = _env_mod.Harness
    append_jsonl_locked = _env_mod.append_jsonl_locked
    atomic_write_json = _env_mod.atomic_write_json
    detect_harness = _env_mod.detect_harness
    find_repo_root = _env_mod.find_repo_root
    read_json_file = _env_mod.read_json_file
    read_stdin_json = _env_mod.read_stdin_json
    redact_secret_text = _env_mod.redact_secret_text
    resolve_ops_dir = _env_mod.resolve_ops_dir
    safe_cid = _env_mod.safe_cid
    sanitize_antigravity_hook_response = _env_mod.sanitize_antigravity_hook_response

SCHEMA_VERSION = "2.0"
TRACE_FILENAME = "cognitive_traces.jsonl"
FRICTION_CANDIDATES_FILENAME = "friction_candidates.jsonl"
SCARS_INDEX_FILENAME = "graveyard_scars_index.json"
ANTIBODY_COOLDOWN_SECONDS = 1800

_MAX_SANITIZE_DEPTH = 12
_MAX_SIGNATURE_LEN = 64
_MAX_ADVISORY_LEN = 180
_MAX_TRIGGER_LEN = 80
_MAX_INPUT_KEYS = 8
_MAX_SCAR_TEXT_LEN = 4096
_MAX_ARGV_TOKENS = 16
_MAX_TOKEN_LEN = 96
_MAX_SKELETON_LEN = 120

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
_WORD_TOKEN_RE = re.compile(r"[a-z0-9_./:-]{2,}")
_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
_NUM_RE = re.compile(r"^\d+$")
_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_FILE_EXT_RE = re.compile(
    r"\.(?:py|pyi|json|jsonl|md|txt|toml|ya?ml|ini|cfg|sh|ps1|bat|cmd|js|ts|tsx|jsx|whl|exe|pyd|sql|csv)$",
    re.IGNORECASE,
)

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
_RESULT_CONTAINER_KEYS = (
    "toolResult",
    "tool_result",
    "tool_response",
    "response",
    "tool_output",
    "result",
    "output",
)
_EXIT_CODE_KEYS = (
    "exit_code",
    "exitCode",
    "returncode",
    "return_code",
    "status_code",
    "statusCode",
)
_EXIT_CODE_TEXT_KEYS = (
    "stdout",
    "stderr",
    "output",
    "text",
    "content",
    "message",
    "error",
)
_INT_STR_RE = re.compile(r"-?\d+")
_EXIT_CODE_TEXT_RE = re.compile(
    r"(?i)(?:"
    r"(?:command|process)\s+exited\s+with\s+code\s+"
    r"|exited\s+with\s+(?:exit\s+)?(?:code|status)[:=\s]+"
    r"|exit[_ ]?code[:=\s]+"
    r"|returncode[:=\s]+"
    r")(-?\d+)"
)
_INACTIVE_ANTIBODY_STATES = frozenset({
    "hardened_by_test",
    "superseded",
    "expired",
})
_STIGMERGY_BOARD_CACHE: dict[str, Any] = {}
_PATH_TOKEN_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+[/\\])+[A-Za-z0-9_.-]+\.[A-Za-z0-9]+|[A-Za-z0-9_.-]+\.(?:py|pyi|json|jsonl|md|ts|tsx|js|jsx|toml|ya?ml|sh|ps1)"
)
_TEST_CMD_RE = re.compile(
    r"\b(?:pytest|unittest|npm\s+test|pnpm\s+test|cargo\s+test|go\s+test|vitest|jest)\b",
    re.IGNORECASE,
)


def _get_stigmergy_api() -> tuple[Any, Any, Any] | None:
    try:
        from fractalpus.stigmergic_board import (
            StigmergicBoard,
            resolve_shared_board_dir,
            sanitize_public_text,
        )

        return StigmergicBoard, resolve_shared_board_dir, sanitize_public_text
    except Exception:
        return None


def _get_cached_stigmergy_board(anchor: Path) -> Any | None:
    api = _get_stigmergy_api()
    if api is None:
        return None
    board_cls, resolve_fn, _ = api
    board_dir = resolve_fn(repo_path=anchor)
    key = str(board_dir)
    cached = _STIGMERGY_BOARD_CACHE.get(key)
    if cached is not None and cached.db_path.is_file():
        return cached
    board = board_cls(board_dir=board_dir)
    _STIGMERGY_BOARD_CACHE[key] = board
    return board


def _sanitize_stigmergy_text(text: str, sanitize_fn: Any | None = None) -> str:
    raw = str(text or "")
    if callable(sanitize_fn):
        try:
            raw = str(sanitize_fn(raw))
        except Exception:
            pass
    cleaned, _ = _redact_string(raw)
    return cleaned


def _extract_candidate_scopes(
    tool_name: str,
    tool_input: Any,
    workspace: str,
) -> list[str]:
    """Derive normalized hierarchical scopes for stigmergic board matching."""
    scopes: list[str] = []
    seen: set[str] = set()

    def _add(raw_scope: str) -> None:
        norm = str(raw_scope or "").strip().replace("\\", "/").strip("/")
        while "//" in norm:
            norm = norm.replace("//", "/")
        if norm and norm not in seen:
            seen.add(norm)
            scopes.append(norm)

    repo_root: Path | None = None
    if workspace:
        try:
            repo_root = find_repo_root(Path(workspace).resolve()).resolve()
        except OSError:
            repo_root = None

    if isinstance(tool_input, Mapping):
        for pkey in _PATH_ARG_KEYS:
            raw_path = tool_input.get(pkey)
            if isinstance(raw_path, str) and raw_path.strip():
                p = Path(raw_path.strip())
                norm_raw = raw_path.strip().replace("\\", "/")
                if repo_root is not None:
                    try:
                        candidate = p if p.is_absolute() else (Path(workspace) / p)
                        rel = candidate.resolve().relative_to(repo_root)
                        _add(rel.as_posix())
                    except (ValueError, OSError):
                        pass
                _add(norm_raw.lstrip("./"))
                if p.name:
                    _add(p.name)

    cmd = _extract_command_string(tool_input)
    if cmd:
        if re.search(r"\bgh\s+pr\s+create\b", cmd, re.IGNORECASE):
            _add("git/pr")
        for match in _PATH_TOKEN_RE.finditer(cmd):
            tok = match.group(0).replace("\\", "/").lstrip("./")
            if _TEST_CMD_RE.search(cmd) and not tok.startswith("tests/"):
                _add(f"tests/{tok}")
            _add(tok)
            base = tok.rsplit("/", 1)[-1]
            if base:
                _add(base)
        if _TEST_CMD_RE.search(cmd):
            _add("tests/pytest")
        action = _extract_command_action(tool_input)
        if action:
            _add(f"cmd/{action}")

    norm_tool = _normalize_token(tool_name)
    if norm_tool:
        _add(f"tool/{norm_tool}")

    return scopes


def _scope_matches(pheromone_scope: str, candidate_scopes: list[str]) -> bool:
    p_norm = pheromone_scope.strip().replace("\\", "/").strip("/").lower()
    if not p_norm:
        return False
    for cand in candidate_scopes:
        c_norm = cand.strip().replace("\\", "/").strip("/").lower()
        if not c_norm:
            continue
        if p_norm == c_norm:
            return True
        if p_norm.startswith(c_norm + "/") or c_norm.startswith(p_norm + "/"):
            return True
        if p_norm.endswith("/" + c_norm) or c_norm.endswith("/" + p_norm):
            return True
    return False


def sense_stigmergy_advisories(
    tool_name: str,
    tool_input: Any,
    *,
    workspace: str = "",
    limit: int = 2,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Sense active, non-expired pheromones matching target files/commands/scopes."""
    if limit <= 0:
        return []
    try:
        api = _get_stigmergy_api()
        if api is None:
            return []
        _, resolve_fn, sanitize_fn = api
        anchor = Path(workspace) if workspace else Path.cwd()
        board_dir = resolve_fn(repo_path=anchor)
        db_path = board_dir / "board.sqlite3"
        if not db_path.is_file():
            return []
        board = _get_cached_stigmergy_board(anchor)
        if board is None:
            return []
        candidate_scopes = _extract_candidate_scopes(tool_name, tool_input, workspace)
        if not candidate_scopes:
            return []
        ts = time.time() if now is None else float(now)
        active = board.recall(prefix="", min_strength=0.05, now=ts)
        if not active:
            return []

        matched: list[tuple[int, float, Any]] = []
        for ph in active:
            if not _scope_matches(ph.scope, candidate_scopes):
                continue
            eff = ph.effective_strength(ts)
            if eff < 0.05:
                continue
            # Prioritize repel hazards first, then high-signal attract pheromones.
            priority = 0 if ph.kind == "repel" else (1 if ph.kind == "attract" else 2)
            matched.append((priority, -eff, ph))

        matched.sort(key=lambda item: (item[0], item[1]))
        out: list[dict[str, Any]] = []
        for _, _, ph in matched[:limit]:
            safe_scope = _truncate_text(
                _sanitize_stigmergy_text(ph.scope, sanitize_fn), 64
            )
            safe_summary = _truncate_text(
                _sanitize_stigmergy_text(ph.summary, sanitize_fn), 140
            )
            out.append({
                "kind": ph.kind,
                "scope": safe_scope,
                "summary": safe_summary,
                "pheromone_id": ph.pheromone_id,
            })
        return out
    except Exception:
        return []


def publish_stigmergy_repel(
    *,
    tool_name: str,
    tool_input: Any,
    workspace: str = "",
    status: str = "error",
    exit_code: int | None = None,
    hook_decision: str | None = None,
    author_cid: str = "",
    ttl_seconds: float = 1800.0,
) -> bool:
    """Publish a secret-redacted `repel` pheromone on friction/error (fail-open)."""
    try:
        api = _get_stigmergy_api()
        if api is None:
            return False
        _, _, sanitize_fn = api
        anchor = Path(workspace) if workspace else Path.cwd()
        board = _get_cached_stigmergy_board(anchor)
        if board is None:
            return False
        candidate_scopes = _extract_candidate_scopes(tool_name, tool_input, workspace)
        scope = candidate_scopes[0] if candidate_scopes else f"tool/{_normalize_token(tool_name)}"
        safe_scope = _sanitize_stigmergy_text(scope, sanitize_fn).replace("\\", "/").strip("/")
        if not safe_scope:
            safe_scope = "tool/unknown"
        reason_parts = [f"status={status}"]
        if exit_code is not None:
            reason_parts.append(f"exit={exit_code}")
        if hook_decision:
            reason_parts.append(f"decision={hook_decision}")
        raw_cmd = _extract_command_string(tool_input)
        raw_summary = f"{tool_name} ({' '.join(reason_parts)})"
        if raw_cmd:
            raw_summary = f"{raw_summary}: {raw_cmd}"
        safe_summary = _truncate_text(
            _sanitize_stigmergy_text(raw_summary, sanitize_fn), 220
        )
        tags: list[str] = ["friction"]
        if hook_decision == "deny":
            tags.append("hook_deny")
        if exit_code is not None and exit_code != 0:
            tags.append("nonzero_exit")
        board.post(
            kind="repel",
            scope=safe_scope,
            summary=safe_summary,
            evidence=None,
            author_cid=_sanitize_stigmergy_text(author_cid, sanitize_fn),
            ttl_seconds=ttl_seconds,
            tags=tuple(tags),
        )
        return True
    except Exception:
        return False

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
    out = redact_secret_text(text, max_len=0)
    if out != text:
        redacted = True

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


# ---------------------------------------------------------------------------
# Scar / Antibody index loading & O(1) lookup (v2.0 inverted + v1.0 fallback)
# ---------------------------------------------------------------------------

def _is_entry_active(entry: Mapping[str, Any]) -> bool:
    if entry.get("quarantined") is True:
        return False
    state = entry.get("antibody_state")
    if state is None or str(state).strip() == "":
        return True
    state_low = str(state).strip().lower()
    if state_low in _INACTIVE_ANTIBODY_STATES:
        return False
    return state_low == "active"


def _format_scar_record(scar_id: str, entry: Mapping[str, Any], source: str) -> dict[str, Any]:
    raw_trigger = str(
        entry.get("trigger_matcher")
        or entry.get("title")
        or entry.get("symptom_pattern")
        or scar_id
    )
    raw_adv = str(
        entry.get("advice")
        or entry.get("antibody_advice")
        or entry.get("advisory")
        or entry.get("mitigation")
        or entry.get("summary")
        or entry.get("lesson")
        or entry.get("symptom_pattern")
        or raw_trigger
    )
    trigger, _ = _redact_string(raw_trigger)
    advisory, _ = _redact_string(raw_adv)
    return {
        "scar_id": scar_id,
        "title": _truncate_text(trigger, _MAX_TRIGGER_LEN),
        "trigger": _truncate_text(trigger, _MAX_TRIGGER_LEN),
        "advisory": _truncate_text(advisory, _MAX_ADVISORY_LEN),
        "source": source,
    }


def _extract_tokens_for_lookup(text_low: str) -> set[str]:
    tokens: set[str] = set()
    for match in _WORD_TOKEN_RE.findall(text_low):
        tokens.add(match)
        if "/" in match or "\\" in match:
            base = match.replace("\\", "/").rsplit("/", 1)[-1]
            if len(base) >= 2:
                tokens.add(base)
        if "_" in match or "-" in match:
            for part in re.split(r"[_-]+", match):
                if len(part) >= 2:
                    tokens.add(part)
    return tokens


def _entry_regex_values(entry: Mapping[str, Any]) -> list[str]:
    values: list[str] = []
    seen: set[str] = set()
    for key in ("cmd_regex", "regex"):
        raw_regex = entry.get(key)
        if not raw_regex:
            continue
        regex_list = raw_regex if isinstance(raw_regex, list) else [raw_regex]
        for rx in regex_list:
            rx_str = str(rx or "").strip()
            if rx_str and rx_str not in seen:
                seen.add(rx_str)
                values.append(rx_str)
    return values


def _matches_index_entry(entry: Mapping[str, Any], tool_low: str, text_low: str, raw_text: str) -> bool:
    tools = entry.get("tools")
    if isinstance(tools, list) and tools:
        allowed_tools = {str(t).strip().lower() for t in tools if str(t).strip()}
        if allowed_tools and tool_low not in allowed_tools:
            return False

    for list_key in ("patterns", "keywords", "triggers", "terms", "tokens"):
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

    for str_key in ("trigger_matcher", "symptom_pattern"):
        raw_val = entry.get(str_key)
        if isinstance(raw_val, str) and raw_val.strip():
            needle = raw_val.strip().lower()
            if len(needle) >= 2 and needle in text_low:
                return True

    for rx_str in _entry_regex_values(entry):
        try:
            if re.search(rx_str, raw_text, re.IGNORECASE):
                return True
        except re.error:
            continue
    return False


def _load_index_data(index_path: Path) -> Any:
    return read_json_file(index_path, default=None)


def _add_candidate_ids(target: set[str], raw_ids: Any) -> None:
    if isinstance(raw_ids, list):
        for sid in raw_ids:
            s = str(sid or "").strip()
            if s:
                target.add(s)
    elif isinstance(raw_ids, str) and raw_ids.strip():
        target.add(raw_ids.strip())


def _match_v2_inverted_index(
    data: Mapping[str, Any],
    tool_low: str,
    combined_low: str,
    combined: str,
    limit: int,
) -> tuple[list[dict[str, Any]], set[str]]:
    scars_map = data.get("scars")
    if not isinstance(scars_map, Mapping):
        return [], set()

    suppressed_ids: set[str] = set()
    for raw_sid, raw_entry in scars_map.items():
        sid = str(raw_sid or "").strip()
        if sid and isinstance(raw_entry, Mapping) and not _is_entry_active(raw_entry):
            suppressed_ids.add(sid)

    candidate_ids: set[str] = set()

    by_tool = data.get("by_tool")
    if isinstance(by_tool, Mapping) and tool_low:
        _add_candidate_ids(candidate_ids, by_tool.get(tool_low))
        _add_candidate_ids(candidate_ids, by_tool.get("*"))

    by_token = data.get("by_token")
    if isinstance(by_token, Mapping):
        for tok in _extract_tokens_for_lookup(combined_low):
            if tok in by_token:
                _add_candidate_ids(candidate_ids, by_token.get(tok))

    by_glob_prefix = data.get("by_glob_prefix")
    if isinstance(by_glob_prefix, Mapping):
        norm_text = combined_low.replace("\\", "/")
        for prefix, ids in by_glob_prefix.items():
            pref_str = str(prefix or "").strip().lower().replace("\\", "/")
            if pref_str and pref_str in norm_text:
                _add_candidate_ids(candidate_ids, ids)

    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for sid in sorted(candidate_ids):
        if sid in seen_ids or sid in suppressed_ids:
            continue
        entry = scars_map.get(sid)
        if not isinstance(entry, Mapping):
            continue
        if not _is_entry_active(entry):
            suppressed_ids.add(sid)
            continue
        # For inverted-index hits, accept if explicit matchers pass OR if no
        # restrictive matchers exist beyond the inverted index keys.
        has_explicit = any(
            entry.get(k)
            for k in ("patterns", "keywords", "triggers", "terms", "tokens", "regex", "cmd_regex", "trigger_matcher", "symptom_pattern")
        )
        if has_explicit:
            matched = _matches_index_entry(entry, tool_low, combined_low, combined)
            # If the scar matched via inverted index (by_token / by_glob_prefix / by_tool)
            # and its explicit matcher is just a regex or keyword list, verify it.
            if not matched:
                # Check if tools filter rejected it.
                tools = entry.get("tools")
                if isinstance(tools, list) and tools:
                    allowed = {str(t).strip().lower() for t in tools if str(t).strip()}
                    if allowed and tool_low not in allowed:
                        continue
                # If entry only has trigger_matcher that is human text, allow index hit.
                if not any(entry.get(k) for k in ("patterns", "keywords", "triggers", "terms", "tokens", "regex", "cmd_regex")):
                    matched = True
            if not matched:
                continue
        results.append(_format_scar_record(sid, entry, "index"))
        seen_ids.add(sid)
        if len(results) >= limit:
            return results, suppressed_ids

    # Evaluate regex_candidates only when we still have room.
    regex_candidates = data.get("regex_candidates")
    if isinstance(regex_candidates, list) and len(results) < limit:
        for cand in regex_candidates:
            if isinstance(cand, Mapping):
                sid = str(cand.get("scar_id") or cand.get("id") or "").strip()
                rx_str = str(cand.get("cmd_regex") or cand.get("regex") or "").strip()
                if not sid or sid in seen_ids or sid in suppressed_ids:
                    continue
                entry = scars_map.get(sid) if isinstance(scars_map.get(sid), Mapping) else cand
                if not _is_entry_active(entry):
                    suppressed_ids.add(sid)
                    continue
                if rx_str:
                    try:
                        if not re.search(rx_str, combined, re.IGNORECASE):
                            continue
                    except re.error:
                        continue
                elif not _matches_index_entry(entry, tool_low, combined_low, combined):
                    continue
                results.append(_format_scar_record(sid, entry, "index"))
                seen_ids.add(sid)
                if len(results) >= limit:
                    break
            elif isinstance(cand, str):
                sid = cand.strip()
                if not sid or sid in seen_ids or sid in suppressed_ids:
                    continue
                entry = scars_map.get(sid)
                if not isinstance(entry, Mapping):
                    continue
                if not _is_entry_active(entry):
                    suppressed_ids.add(sid)
                    continue
                if _matches_index_entry(entry, tool_low, combined_low, combined):
                    results.append(_format_scar_record(sid, entry, "index"))
                    seen_ids.add(sid)
                    if len(results) >= limit:
                        break

    return results, suppressed_ids


def _extract_scar_entries_v1(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, Mapping)]
    if isinstance(data, Mapping):
        for key in ("scars", "entries", "items"):
            candidate = data.get(key)
            if isinstance(candidate, list):
                return [item for item in candidate if isinstance(item, Mapping)]
    return []


def match_scar_advisories(
    tool_name: str,
    payload_text: str,
    ops_dir: Path | None = None,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Return up to `limit` unique, redacted active Causal Graveyard advisories."""
    if limit <= 0:
        return []

    clean_tool, _ = _redact_string(str(tool_name or ""))
    clean_text, _ = _redact_string(str(payload_text or "")[:_MAX_SCAR_TEXT_LEN])
    tool_low = clean_tool.strip().lower()
    combined = f"{clean_tool} {clean_text}"
    combined_low = combined.lower()

    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    suppressed_ids: set[str] = set()

    if ops_dir is not None:
        index_path = Path(ops_dir) / SCARS_INDEX_FILENAME
        data = _load_index_data(index_path)
        if isinstance(data, Mapping) and isinstance(data.get("scars"), Mapping):
            v2_results, suppressed_ids = _match_v2_inverted_index(
                data, tool_low, combined_low, combined, limit
            )
            results.extend(v2_results)
            seen_ids.update(r["scar_id"] for r in v2_results)
            if len(results) >= limit:
                return results
        elif data is not None:
            for entry in _extract_scar_entries_v1(data):
                scar_id = str(entry.get("scar_id") or entry.get("id") or "").strip()
                if not scar_id or scar_id in seen_ids:
                    continue
                if not _is_entry_active(entry):
                    suppressed_ids.add(scar_id)
                    continue
                if not _matches_index_entry(entry, tool_low, combined_low, combined):
                    continue
                results.append(_format_scar_record(scar_id, entry, "index"))
                seen_ids.add(scar_id)
                if len(results) >= limit:
                    return results

    for scar in _BUILTIN_SCARS:
        scar_id = scar["scar_id"]
        if scar_id in seen_ids or scar_id in suppressed_ids:
            continue
        if scar["regex"].search(combined):
            results.append({
                "scar_id": scar_id,
                "title": scar["title"],
                "trigger": scar["title"],
                "advisory": scar["advisory"],
                "source": "builtin",
            })
            seen_ids.add(scar_id)
            if len(results) >= limit:
                return results

    return results


# ---------------------------------------------------------------------------
# Normalization, command skeleton, and envelope field extraction
# ---------------------------------------------------------------------------

def _normalize_token(text: str) -> str:
    low = text.strip().lower()
    low = _NON_SIG_CHARS_RE.sub("_", low).strip("_")
    return low or "unknown"


def _extract_command_string(tool_input: Any) -> str:
    if isinstance(tool_input, Mapping):
        for key in _CMD_ARG_KEYS:
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    elif isinstance(tool_input, str):
        return tool_input.strip()
    return ""


def _split_command_tokens(cmd: str) -> list[str]:
    if not cmd:
        return []
    try:
        return shlex.split(cmd, posix=(os.name != "nt"))
    except ValueError:
        return cmd.split()


def _normalize_cmd_token(raw_tok: str) -> str:
    tok = raw_tok.strip().strip("'\"")
    if not tok:
        return ""
    tok, _ = _redact_string(tok)
    if tok == "<REDACTED>" or "[REDACTED" in tok:
        return "<REDACTED>"
    if "<USER_HOME>" in tok:
        return "<PATH>"
    if _URL_RE.match(tok):
        return "<URL>"
    if tok.startswith("-"):
        return tok[:_MAX_TOKEN_LEN]
    if _CMD_ENV_ASSIGN_RE.match(tok):
        key = tok.split("=", 1)[0]
        return f"{key}=<VAL>"[:_MAX_TOKEN_LEN]
    if _NUM_RE.match(tok):
        return "<NUM>"
    if (
        "/" in tok
        or "\\" in tok
        or tok.startswith(("~", "./", "../"))
        or _DRIVE_PATH_RE.match(tok)
        or _FILE_EXT_RE.search(tok)
    ):
        return "<PATH>"
    return tok[:_MAX_TOKEN_LEN]


def _normalize_cmd_head(raw_head: str) -> str:
    head = raw_head.strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".ps1"):
        if head.endswith(suffix):
            head = head[: -len(suffix)]
            break
    return _normalize_token(head)


def _extract_command_action(tool_input: Any) -> str:
    cmd = _extract_command_string(tool_input)
    if not cmd:
        return "exec"
    tokens = _split_command_tokens(cmd)
    idx = 0
    while idx < len(tokens) and _CMD_ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return "exec"
    head = _normalize_cmd_head(tokens[idx])
    if head in ("python", "python3") and idx + 1 < len(tokens):
        sub_idx = idx + 1
        if tokens[sub_idx] == "-B" and sub_idx + 1 < len(tokens):
            sub_idx += 1
        if tokens[sub_idx] == "-m" and sub_idx + 1 < len(tokens):
            return _normalize_token(tokens[sub_idx + 1])
    return head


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


def _build_argv_and_skeleton(tool_name: str, tool_input: Any, signature: str) -> tuple[list[str], str]:
    norm_tool = _normalize_token(tool_name)
    if norm_tool in _SHELL_TOOLS:
        cmd = _extract_command_string(tool_input)
        if not cmd:
            return [], signature
        raw_tokens = _split_command_tokens(cmd)
        argv_template: list[str] = []
        for raw_tok in raw_tokens[:_MAX_ARGV_TOKENS]:
            nt = _normalize_cmd_token(raw_tok)
            if nt:
                argv_template.append(nt)

        idx = 0
        while idx < len(raw_tokens) and _CMD_ENV_ASSIGN_RE.match(raw_tokens[idx]):
            idx += 1
        if idx >= len(raw_tokens):
            return argv_template, "exec"
        head = _normalize_cmd_head(raw_tokens[idx])
        skel_parts: list[str] = [head]
        rest = raw_tokens[idx + 1 :]
        if head in ("python", "python3") and rest:
            r_idx = 0
            if rest[r_idx] == "-B" and r_idx + 1 < len(rest):
                r_idx += 1
            if r_idx + 1 < len(rest) and rest[r_idx] == "-m":
                skel_parts.append("-m")
                skel_parts.append("<MOD>")
            else:
                for tok in rest[:2]:
                    nt = _normalize_cmd_token(tok)
                    if nt:
                        skel_parts.append(nt)
        else:
            for tok in rest[:3]:
                nt = _normalize_cmd_token(tok)
                if nt:
                    skel_parts.append(nt)
        skeleton = " ".join(skel_parts)[:_MAX_SKELETON_LEN]
        return argv_template, skeleton or signature

    if isinstance(tool_input, Mapping):
        for pkey in _PATH_ARG_KEYS:
            val = tool_input.get(pkey)
            if isinstance(val, str) and val.strip():
                return [], f"{norm_tool} <PATH>"[:_MAX_SKELETON_LEN]
    return [], signature


def _compute_fingerprint(signature: str, command_skeleton: str, status: str, exit_code: int | None) -> str:
    material = f"{signature}|{command_skeleton}|{status}|{exit_code}"
    return hashlib.sha256(material.encode("utf-8", errors="replace")).hexdigest()[:16]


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


def _extract_event_type(event: Mapping[str, Any], event_hint: str | None = None) -> str:
    if event_hint == "pre":
        return "PreToolUse"
    if event_hint == "post":
        return "PostToolUse"
    for key in ("event_type", "hook_event_name", "hookEventName", "event"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            low = val.strip().lower()
            if low in ("pre", "pretooluse", "pre_tool_use"):
                return "PreToolUse"
            if low in ("post", "posttooluse", "post_tool_use"):
                return "PostToolUse"
            return val.strip()
    env_event = os.environ.get("FRACTALPUS_HOOK_EVENT", "").strip()
    if env_event:
        low = env_event.lower()
        if low in ("pre", "pretooluse", "pre_tool_use"):
            return "PreToolUse"
        if low in ("post", "posttooluse", "post_tool_use"):
            return "PostToolUse"
        return env_event
    return "tool_call"


def _iter_result_mappings(event: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    containers: list[Mapping[str, Any]] = []
    for key in _RESULT_CONTAINER_KEYS:
        val = event.get(key)
        if isinstance(val, Mapping):
            containers.append(val)
    return containers


def _coerce_exit_code_value(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        stripped = val.strip()
        if _INT_STR_RE.fullmatch(stripped):
            try:
                return int(stripped)
            except ValueError:
                return None
    return None


def _parse_exit_code_from_text(text: str) -> int | None:
    match = _EXIT_CODE_TEXT_RE.search(text)
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _collect_nested_mappings(
    root: Mapping[str, Any],
    *,
    max_depth: int = 4,
) -> list[Mapping[str, Any]]:
    collected: list[Mapping[str, Any]] = []
    seen_ids: set[int] = set()
    queue: list[tuple[Mapping[str, Any], int]] = [(root, 0)]
    while queue:
        cur, depth = queue.pop(0)
        obj_id = id(cur)
        if obj_id in seen_ids:
            continue
        seen_ids.add(obj_id)
        collected.append(cur)
        if depth >= max_depth:
            continue
        for val in cur.values():
            if isinstance(val, Mapping) and id(val) not in seen_ids:
                queue.append((val, depth + 1))
    return collected


def _extract_exit_code(event: Mapping[str, Any]) -> int | None:
    for code_key in _EXIT_CODE_KEYS:
        code = _coerce_exit_code_value(event.get(code_key))
        if code is not None:
            return code

    nested_containers: list[Mapping[str, Any]] = []
    raw_texts: list[str] = []
    for key in _RESULT_CONTAINER_KEYS:
        val = event.get(key)
        if isinstance(val, Mapping):
            nested_containers.extend(_collect_nested_mappings(val, max_depth=4))
        elif isinstance(val, str) and val:
            raw_texts.append(val)

    for container in nested_containers:
        for code_key in _EXIT_CODE_KEYS:
            code = _coerce_exit_code_value(container.get(code_key))
            if code is not None:
                return code

    for text in raw_texts:
        code = _parse_exit_code_from_text(text)
        if code is not None:
            return code

    for container in (event, *nested_containers):
        for tkey in _EXIT_CODE_TEXT_KEYS:
            val = container.get(tkey)
            if isinstance(val, str) and val:
                code = _parse_exit_code_from_text(val)
                if code is not None:
                    return code
    return None


def _extract_duration_ms(event: Mapping[str, Any]) -> float | None:
    for key in ("duration_ms", "durationMs", "elapsed_ms"):
        val = event.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)):
            return round(float(val), 3)
    for container in _iter_result_mappings(event):
        for key in ("duration_ms", "durationMs", "elapsed_ms"):
            val = container.get(key)
            if isinstance(val, bool):
                continue
            if isinstance(val, (int, float)):
                return round(float(val), 3)
    return None


def _extract_status(event: Mapping[str, Any], exit_code: int | None) -> str:
    raw = event.get("status")
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("ok", "success", "succeeded", "pass", "passed"):
            return "ok"
        if low in ("error", "err", "fail", "failed", "exception", "timeout"):
            return "error"
    if event.get("is_error") is True or bool(event.get("error")):
        return "error"
    for container in _iter_result_mappings(event):
        c_raw = container.get("status")
        if isinstance(c_raw, str):
            low = c_raw.strip().lower()
            if low in ("ok", "success", "succeeded", "pass", "passed"):
                return "ok"
            if low in ("error", "err", "fail", "failed", "exception", "timeout"):
                return "error"
        if container.get("is_error") is True or bool(container.get("error")):
            return "error"
    if exit_code is not None:
        return "ok" if exit_code == 0 else "error"
    return "unknown"


def _extract_hook_decision(event: Mapping[str, Any]) -> str | None:
    candidates: list[Any] = [
        event.get("hook_decision"),
        event.get("decision"),
        event.get("permissionDecision"),
    ]
    hso = event.get("hookSpecificOutput")
    if isinstance(hso, Mapping):
        candidates.append(hso.get("permissionDecision"))
        candidates.append(hso.get("decision"))
    for raw in candidates:
        if isinstance(raw, str):
            low = raw.strip().lower()
            if low in ("allow", "deny", "warn"):
                return low
    return None


def _extract_session_and_conversation(event: Mapping[str, Any]) -> tuple[str, str]:
    raw_session = ""
    for key in ("session_id", "sessionId"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            raw_session = val.strip()
            break
    raw_conv = ""
    for key in ("conversationId", "conversation_id"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            raw_conv = val.strip()
            break
    if not raw_session and raw_conv:
        raw_session = raw_conv
    if not raw_conv and raw_session:
        raw_conv = raw_session
    clean_session, _ = _redact_string(raw_session)
    clean_conv, _ = _redact_string(raw_conv)
    return clean_session, clean_conv


def _extract_workspace(event: Mapping[str, Any]) -> str:
    for key in ("cwd", "workspace"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _compute_cwd_rel(workspace: str) -> str:
    if not workspace:
        return ""
    try:
        cwd_path = Path(workspace).resolve()
        repo_root = find_repo_root(cwd_path).resolve()
        rel = cwd_path.relative_to(repo_root)
        posix = rel.as_posix()
        return posix or "."
    except (ValueError, OSError):
        return ""


def _resolve_ops(ops_dir: Path | None, workspace: str) -> Path:
    if ops_dir is not None:
        return Path(ops_dir)
    return resolve_ops_dir(Path(workspace) if workspace else None)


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


# ---------------------------------------------------------------------------
# Per-session antibody cooldown (1800s)
# ---------------------------------------------------------------------------

def _cooldown_path(ops_dir: Path, cid: str) -> Path:
    token = safe_cid(cid or "default")
    return ops_dir / "runtime" / f"antibody_cooldown_{token}.json"


def _filter_and_update_cooldown(
    ops_dir: Path,
    cid: str,
    advisories: list[dict[str, Any]],
    now_epoch: float | None = None,
) -> list[dict[str, Any]]:
    if not advisories:
        return []
    now = time.time() if now_epoch is None else float(now_epoch)
    cpath = _cooldown_path(ops_dir, cid)
    loaded = read_json_file(cpath, default={})
    state: dict[str, Any] = dict(loaded) if isinstance(loaded, Mapping) else {}

    emit: list[dict[str, Any]] = []
    updated = False
    for adv in advisories:
        sid = str(adv.get("scar_id") or "").strip()
        if not sid:
            continue
        last_ts = state.get(sid)
        if isinstance(last_ts, (int, float)) and not isinstance(last_ts, bool):
            if (now - float(last_ts)) < ANTIBODY_COOLDOWN_SECONDS:
                continue
        emit.append(adv)
        state[sid] = now
        updated = True

    if updated:
        try:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(cpath, state)
        except Exception:
            pass
    return emit


# ---------------------------------------------------------------------------
# Core processing & persistence
# ---------------------------------------------------------------------------

def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    try:
        append_jsonl_locked(path, record)
    except Exception:
        return


def _build_friction_candidate(record: Mapping[str, Any]) -> dict[str, Any]:
    receipt_payload = {
        "tool_name": record["tool_name"],
        "command_skeleton": record["command_skeleton"],
        "exit_code": record["exit_code"],
        "status": record["status"],
        "fingerprint": record["fingerprint"],
        "ts_utc": record["ts_utc"],
    }
    falsifying_receipt = json.dumps(
        receipt_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return {
        "schema_version": record["schema_version"],
        "ts_utc": record["ts_utc"],
        "event_type": record["event_type"],
        "session_id": record["session_id"],
        "conversation_id": record["conversation_id"],
        "tool_name": record["tool_name"],
        "signature": record["signature"],
        "command_skeleton": record["command_skeleton"],
        "cwd_rel": record["cwd_rel"],
        "exit_code": record["exit_code"],
        "status": record["status"],
        "hook_decision": record["hook_decision"],
        "fingerprint": record["fingerprint"],
        "falsifying_receipt": falsifying_receipt,
        "redacted": True,
    }


def _process_internal(
    event: dict[str, Any],
    ops_dir: Path | None = None,
    event_hint: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], Path]:
    safe_event = event if isinstance(event, Mapping) else {}
    event_type = _extract_event_type(safe_event, event_hint=event_hint)
    tool_name = _extract_tool_name(safe_event)
    raw_input = _extract_tool_input(safe_event)
    exit_code = _extract_exit_code(safe_event)
    duration_ms = _extract_duration_ms(safe_event)
    status = _extract_status(safe_event, exit_code)
    hook_decision = _extract_hook_decision(safe_event)
    session_id, conversation_id = _extract_session_and_conversation(safe_event)
    workspace = _extract_workspace(safe_event)
    resolved_ops = _resolve_ops(ops_dir, workspace)
    cwd_rel = _compute_cwd_rel(workspace)

    # Sanitize before building signatures, matching scars, or persisting traces.
    clean_tool_name, _ = _redact_string(tool_name)
    clean_event_type, _ = _redact_string(event_type)
    clean_input, _ = sanitize_payload(raw_input)

    signature = _build_signature(clean_tool_name, clean_input)
    argv_template, command_skeleton = _build_argv_and_skeleton(
        clean_tool_name, clean_input, signature
    )
    fingerprint = _compute_fingerprint(signature, command_skeleton, status, exit_code)

    scar_text = _build_scar_search_text(clean_input)
    advisories = match_scar_advisories(
        clean_tool_name,
        scar_text,
        ops_dir=resolved_ops,
        limit=3,
    )

    metadata: dict[str, Any] = {}
    if isinstance(clean_input, Mapping) and clean_input:
        metadata["input_keys"] = sorted(
            str(k)[:40] for k in list(clean_input.keys())[:_MAX_INPUT_KEYS]
        )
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
        "session_id": session_id,
        "conversation_id": conversation_id,
        "tool_name": clean_tool_name,
        "signature": signature,
        "cwd_rel": cwd_rel,
        "argv_template": argv_template,
        "command_skeleton": command_skeleton,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "status": status,
        "hook_decision": hook_decision,
        "fingerprint": fingerprint,
        "redacted": True,
        "metadata": metadata,
    }

    # Final safety pass on the record before writing to disk.
    final_record, _ = sanitize_payload(record)
    if isinstance(final_record, dict):
        final_record["redacted"] = True

    _append_jsonl(resolved_ops / TRACE_FILENAME, final_record)

    # PostToolUse friction candidate spooling (<5ms hot path).
    is_friction = (
        status == "error"
        or hook_decision == "deny"
        or (exit_code is not None and exit_code != 0)
        or safe_event.get("is_error") is True
    )
    if is_friction and event_hint != "pre":
        candidate = _build_friction_candidate(final_record)
        _append_jsonl(resolved_ops / "runtime" / FRICTION_CANDIDATES_FILENAME, candidate)
        publish_stigmergy_repel(
            tool_name=clean_tool_name,
            tool_input=clean_input,
            workspace=workspace,
            status=status,
            exit_code=exit_code,
            hook_decision=hook_decision,
            author_cid=conversation_id,
        )

    return final_record, advisories, resolved_ops


def process_hook_event(
    event: dict[str, Any],
    ops_dir: Path | None = None,
) -> dict[str, Any]:
    """Process one hook event, append sanitized JSONL trace, and return the record."""
    record, _, _ = _process_internal(event, ops_dir=ops_dir)
    return record


def _read_stdin_event() -> dict[str, Any] | None:
    parsed = read_stdin_json(default={})
    return parsed if isinstance(parsed, dict) and parsed else None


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


def _parse_event_arg(argv: list[str] | None) -> str | None:
    if not argv:
        return None
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--event" and idx + 1 < len(argv):
            val = argv[idx + 1].strip().lower()
            if val in ("pre", "pretooluse", "pre_tool_use"):
                return "pre"
            if val in ("post", "posttooluse", "post_tool_use"):
                return "post"
            idx += 2
            continue
        if arg.startswith("--event="):
            val = arg.split("=", 1)[1].strip().lower()
            if val in ("pre", "pretooluse", "pre_tool_use"):
                return "pre"
            if val in ("post", "posttooluse", "post_tool_use"):
                return "post"
        idx += 1
    return None


def _format_advisory_output(
    advisories: list[dict[str, Any]],
    antibody_mode: bool,
    stigmergy_advisories: list[dict[str, Any]] | None = None,
    *,
    is_antigravity: bool = False,
) -> str | None:
    stigs = stigmergy_advisories or []
    if not advisories and not stigs:
        return "{}" if antibody_mode else None
    parts: list[str] = []
    for adv in advisories:
        scar_id = adv["scar_id"]
        trigger = adv.get("trigger") or adv.get("title") or scar_id
        advice = adv.get("advisory") or trigger
        if antibody_mode:
            parts.append(f"[ANTIBODY scar_id={scar_id}] {trigger} \u2014 {advice}")
        else:
            parts.append(f"[GRAVEYARD SCAR] {scar_id}: {advice}")
    for st in stigs:
        kind = st.get("kind") or "repel"
        scope = st.get("scope") or "unknown"
        summary = st.get("summary") or scope
        parts.append(f"[STIGMERGY {kind} scope={scope}] {summary}")
    combined, _ = _redact_string(" | ".join(parts))
    if is_antigravity:
        payload = sanitize_antigravity_hook_response({"systemMessage": combined})
        return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    return json.dumps({"additionalContext": combined}, ensure_ascii=True, separators=(",", ":"))


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError, OSError):
                pass


def main(argv: list[str] | None = None) -> int:
    """Strictly fail-open CLI entry point for PreToolUse / PostToolUse hooks."""
    _ensure_utf8_stdio()
    args = sys.argv[1:] if argv is None else argv
    event_hint = _parse_event_arg(args)
    try:
        event = _read_stdin_event()
        if event is None:
            event = _build_env_event()
        if event is None:
            if event_hint == "pre":
                sys.stdout.write("{}\n")
            return 0
        record, advisories, resolved_ops = _process_internal(
            event, ops_dir=None, event_hint=event_hint
        )
        is_ag = detect_harness(event) == Harness.ANTIGRAVITY
        if event_hint == "pre":
            cid = record.get("conversation_id") or record.get("session_id") or "default"
            emit = _filter_and_update_cooldown(resolved_ops, str(cid), advisories)
            raw_input = _extract_tool_input(event)
            clean_input, _ = sanitize_payload(raw_input)
            stigs = sense_stigmergy_advisories(
                record.get("tool_name", ""),
                clean_input,
                workspace=_extract_workspace(event),
            )
            output = _format_advisory_output(
                emit,
                antibody_mode=True,
                stigmergy_advisories=stigs,
                is_antigravity=is_ag,
            )
            sys.stdout.write((output or "{}") + "\n")
        else:
            output = _format_advisory_output(
                advisories,
                antibody_mode=False,
                is_antigravity=is_ag,
            )
            if output:
                sys.stdout.write(output + "\n")
    except Exception:
        if event_hint == "pre":
            try:
                sys.stdout.write("{}\n")
            except Exception:
                pass
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
