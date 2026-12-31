"""Canonical hook envelope, harness detection, formatting, and I/O helpers.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import random
import re
import sys
import tempfile
import time
from typing import Any, Iterator

__all__ = [
    "Harness",
    "EventType",
    "HookEvent",
    "read_stdin_json",
    "read_json_file",
    "detect_harness",
    "parse_hook_event",
    "format_hook_response",
    "ANTIGRAVITY_PROTOJSON_FIELDS",
    "sanitize_antigravity_hook_response",
    "emit_response",
    "find_repo_root",
    "resolve_ops_dir",
    "resolve_shifts_dir",
    "safe_cid",
    "CanonicalIdentity",
    "extract_host_instance_id",
    "resolve_canonical_identity",
    "resolve_canonical_cid",
    "record_session_start_binding",
    "resolve_session_start_binding",
    "lock_path_for",
    "replace_with_retry",
    "file_lock",
    "atomic_write_json",
    "append_jsonl_locked",
    "ensure_scripts_on_path",
    "load_script_module",
    "check_or_claim_receipt",
    "redact_secret_text",
]


class Harness(str, Enum):
    ANTIGRAVITY = "antigravity"
    CODEX = "codex"
    CLAUDE_CODE = "claude_code"
    CURSOR = "cursor"
    GENERIC = "generic"


class EventType(str, Enum):
    SESSION_START = "SessionStart"
    PRE_INVOCATION = "PreInvocation"
    PRE_TOOL_USE = "PreToolUse"
    POST_TOOL_USE = "PostToolUse"
    UNKNOWN = "unknown"


@dataclass
class HookEvent:
    harness: Harness = Harness.GENERIC
    event_type: EventType = EventType.UNKNOWN
    tool_name: str = ""
    tool_input: dict[str, Any] = field(default_factory=dict)
    tool_output: Any = None
    tool_result: dict[str, Any] | None = None
    conversation_id: str = ""
    session_id: str = ""
    cwd: str = ""
    workspace_paths: list[str] = field(default_factory=list)
    transcript_path: str = ""
    artifact_dir: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


_ANTIGRAVITY_KEYS = frozenset({
    "toolCall",
    "toolResult",
    "conversationId",
    "cascadeId",
    "cascade_id",
    "trajectoryId",
    "trajectory_id",
    "workspacePaths",
    "transcriptPath",
    "artifactDirectoryPath",
    "terminationBehavior",
    "injectSteps",
})

_CID_PAYLOAD_KEYS: tuple[str, ...] = (
    "conversationId",
    "conversation_id",
    "cascadeId",
    "cascade_id",
    "trajectoryId",
    "trajectory_id",
    "sessionId",
    "session_id",
    "composer_id",
    "chatId",
    "chat_id",
    "threadId",
    "thread_id",
)

_CID_ENV_VARS: tuple[str, ...] = (
    "ANTIGRAVITY_CONVERSATION_ID",
    "FRACTALPUS_CONVERSATION_ID",
    "CLAUDE_SESSION_ID",
    "CODEX_SESSION_ID",
)

_HOST_INSTANCE_PAYLOAD_KEYS: tuple[str, ...] = (
    "hostInstanceId",
    "host_instance_id",
    "instanceId",
    "instance_id",
    "windowId",
    "window_id",
)

_HOST_INSTANCE_ENV_VARS: tuple[str, ...] = (
    "FRACTALPUS_HOST_INSTANCE_ID",
    "ANTIGRAVITY_HOST_INSTANCE_ID",
    "ANTIGRAVITY_LS_ADDRESS",
)

_SESSION_BINDINGS_FILENAME = ".session_host_bindings.json"

_BRAIN_CID_PATH_RE = re.compile(r"[/\\]brain[/\\]([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(?:[/\\]|$)")

_UUID_EXACT_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


@dataclass(frozen=True)
class CanonicalIdentity:
    """Result of canonical conversation identity resolution across all hooks and autopilot."""

    cid: str = ""
    status: str = "unknown"  # "ok" | "unknown" | "conflict"
    source: str = "none"  # "payload" | "path_ancestry" | "session_binding" | "conflict" | "none"
    reason: str = ""
    candidates: tuple[str, ...] = ()


def _normalize_cid_for_cmp(cid: str) -> str:
    cleaned = str(cid or "").strip()
    if _UUID_EXACT_RE.match(cleaned):
        return cleaned.lower()
    return cleaned


def _norm_workspace_path(path_val: str | Path) -> str:
    try:
        resolved = Path(path_val).expanduser().resolve()
    except OSError:
        resolved = Path(path_val).expanduser()
    return os.path.normcase(str(resolved))


def extract_host_instance_id(payload: dict[str, Any] | None) -> str:
    """Extract a host-instance identifier from payload or host-instance env vars."""
    if isinstance(payload, dict):
        for key in _HOST_INSTANCE_PAYLOAD_KEYS:
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for container_key in ("metadata", "context", "host", "session"):
            sub = payload.get(container_key)
            if isinstance(sub, dict):
                for key in _HOST_INSTANCE_PAYLOAD_KEYS:
                    val = sub.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
    for env_key in _HOST_INSTANCE_ENV_VARS:
        ev = os.environ.get(env_key, "").strip()
        if ev:
            return ev
    return ""


def _candidate_workspace_roots(payload: dict[str, Any] | None) -> list[Path]:
    if not isinstance(payload, dict):
        return []
    roots: list[Path] = []
    seen: set[str] = set()
    raw_candidates: list[Any] = [payload.get("cwd")]
    for ws_key in ("workspacePaths", "workspace_paths", "workspace_roots"):
        vals = payload.get(ws_key)
        if isinstance(vals, list):
            raw_candidates.extend(vals)
        elif isinstance(vals, str):
            raw_candidates.append(vals)
    for item in raw_candidates:
        if isinstance(item, str) and item.strip():
            norm = _norm_workspace_path(item.strip())
            if norm not in seen:
                seen.add(norm)
                roots.append(Path(item.strip()))
    return roots


def lock_path_for(target: str | Path) -> Path:
    """Return the canonical idempotent lock file path for ``target``.

    Strips trailing ``.lock`` suffixes so calling
    ``lock_path_for(lock_path_for(p)) == lock_path_for(p)`` and callers never
    create ``*.lock.lock`` double-locks.
    """
    resolved = Path(target).resolve()
    name = resolved.name
    while name.endswith(".lock"):
        name = name[: -len(".lock")]
    if not name:
        name = "state"
    stem = name if name.startswith(".") else f".{name}"
    return resolved.parent / f"{stem}.lock"


def replace_with_retry(
    src: str | Path,
    dst: str | Path,
    *,
    max_attempts: int = 8,
    base_delay_s: float = 0.01,
) -> None:
    """Atomically replace ``dst`` with ``src``, retrying transient Windows sharing errors."""
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            retryable = isinstance(exc, PermissionError) or winerror in (5, 32)
            if not retryable or attempt + 1 >= attempts:
                raise
            delay = base_delay_s * (2 ** min(attempt, 5)) + random.uniform(0.0, base_delay_s)
            time.sleep(delay)


@contextmanager
def _strict_file_lock(lock_path: Path, timeout_s: float = 0.5) -> Iterator[None]:
    """Exclusive cross-platform file lock that raises TimeoutError instead of entering unlocked."""
    target = lock_path_for(lock_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    fh = open(target, "a+b")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt  # type: ignore[import-not-found]

            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"failed to acquire exclusive lock: {target}") from exc
                    time.sleep(0.01)
            yield
            return
        import fcntl  # type: ignore[import-not-found]

        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"failed to acquire exclusive lock: {target}") from exc
                time.sleep(0.01)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt  # type: ignore[import-not-found]

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl  # type: ignore[import-not-found]

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def record_session_start_binding(
    ws_root: str | Path,
    cid: str,
    payload: dict[str, Any] | None = None,
    *,
    host_instance_id: str | None = None,
) -> bool:
    """Persist a trusted SessionStart host-instance + workspace -> CID binding under `.ops/`.

    Fails closed when exclusive locking cannot be acquired, and marks concurrent reuse of the
    same host-instance + workspace by a different CID as ``ambiguous`` instead of silently
    reassigning CID-less events to the newest session.
    """
    clean_cid = str(cid or "").strip()
    if not clean_cid or clean_cid.lower() in ("default", "unknown"):
        return False
    norm_cid = _normalize_cid_for_cmp(clean_cid)
    host_id = str(host_instance_id or extract_host_instance_id(payload) or "").strip()
    if not host_id:
        return False
    try:
        root_path = Path(ws_root).expanduser().resolve()
    except OSError:
        root_path = Path(ws_root).expanduser()
    ops_dir = root_path / ".ops"
    if not ops_dir.is_dir():
        return False
    binding_path = ops_dir / _SESSION_BINDINGS_FILENAME
    lock_path = lock_path_for(binding_path)
    norm_ws = _norm_workspace_path(root_path)
    try:
        with _strict_file_lock(lock_path, timeout_s=0.5):
            existing = read_json_file(binding_path, default={})
            data = dict(existing) if isinstance(existing, dict) else {}
            bindings = dict(data.get("bindings")) if isinstance(data.get("bindings"), dict) else {}
            prev = bindings.get(host_id)
            if isinstance(prev, dict):
                prev_ws = str(prev.get("workspace_root") or "").strip()
                prev_cid = str(prev.get("cid") or "").strip()
                prev_status = str(prev.get("status") or "ok").strip().lower()
                same_ws = bool(prev_ws) and _norm_workspace_path(prev_ws) == norm_ws
                if same_ws and (
                    prev_status == "ambiguous"
                    or (prev_cid and _normalize_cid_for_cmp(prev_cid) != norm_cid)
                ):
                    seen_cids = {
                        str(c).strip()
                        for c in (prev.get("cids") or [])
                        if isinstance(c, str) and c.strip()
                    }
                    if prev_cid:
                        seen_cids.add(prev_cid)
                    seen_cids.add(clean_cid)
                    bindings[host_id] = {
                        "cid": "",
                        "status": "ambiguous",
                        "cids": sorted(seen_cids),
                        "workspace_root": norm_ws,
                        "updated_epoch": time.time(),
                    }
                    data["schema_version"] = 1
                    data["bindings"] = bindings
                    atomic_write_json(binding_path, data)
                    return False
            bindings[host_id] = {
                "cid": clean_cid,
                "status": "ok",
                "workspace_root": norm_ws,
                "updated_epoch": time.time(),
            }
            data["schema_version"] = 1
            data["bindings"] = bindings
            atomic_write_json(binding_path, data)
        return True
    except (OSError, TimeoutError):
        return False


def resolve_session_start_binding(
    payload: dict[str, Any] | None,
    *,
    host_instance_id: str | None = None,
) -> str:
    """Resolve CID strictly via unambiguous SessionStart (host_instance_id + workspace_root) binding."""
    if not isinstance(payload, dict):
        return ""
    host_id = str(host_instance_id or extract_host_instance_id(payload) or "").strip()
    if not host_id:
        return ""
    for ws_cand in _candidate_workspace_roots(payload):
        norm_ws = _norm_workspace_path(ws_cand)
        ops_dir = ws_cand / ".ops"
        binding_path = ops_dir / _SESSION_BINDINGS_FILENAME
        if not binding_path.is_file():
            continue
        data = read_json_file(binding_path, default=None)
        if not isinstance(data, dict):
            continue
        bindings = data.get("bindings")
        if not isinstance(bindings, dict):
            continue
        entry = bindings.get(host_id)
        if not isinstance(entry, dict):
            continue
        if str(entry.get("status") or "ok").strip().lower() == "ambiguous":
            return ""
        entry_ws = str(entry.get("workspace_root") or "").strip()
        entry_cid = str(entry.get("cid") or "").strip()
        if not entry_ws or not entry_cid or entry_cid.lower() in ("default", "unknown"):
            continue
        if _norm_workspace_path(entry_ws) == norm_ws:
            return entry_cid
    return ""


def resolve_canonical_identity(
    payload: dict[str, Any] | None,
    *,
    allow_session_binding: bool = True,
) -> CanonicalIdentity:
    """Single canonical CID resolver shared across all hooks and autopilot rotation.

    Precedence:
      1. Explicit canonical CID from payload (including nested metadata/context/conversation/session)
      2. Validated transcriptPath / artifactDirectoryPath ancestry
      3. Trusted SessionStart host-instance + workspace binding

    Rejects conflicting identities instead of silently choosing one.
    Never guesses the newest transcript globally and never returns ``'default'``.
    """
    if not isinstance(payload, dict):
        return CanonicalIdentity(
            cid="",
            status="unknown",
            source="none",
            reason="invalid_payload",
        )

    explicit_by_norm: dict[str, str] = {}
    for key in _CID_PAYLOAD_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            cleaned = val.strip()
            explicit_by_norm.setdefault(_normalize_cid_for_cmp(cleaned), cleaned)
    for container_key in ("metadata", "context", "conversation", "session"):
        sub = payload.get(container_key)
        if isinstance(sub, dict):
            for key in _CID_PAYLOAD_KEYS + ("id",):
                val = sub.get(key)
                if isinstance(val, str) and val.strip():
                    cleaned = val.strip()
                    explicit_by_norm.setdefault(_normalize_cid_for_cmp(cleaned), cleaned)

    path_by_norm: dict[str, str] = {}
    for path_key in ("artifactDirectoryPath", "artifact_dir", "transcriptPath", "transcript_path"):
        pval = payload.get(path_key)
        if isinstance(pval, str) and pval.strip():
            m = _BRAIN_CID_PATH_RE.search(pval)
            if m:
                pcid = m.group(1)
                path_by_norm.setdefault(_normalize_cid_for_cmp(pcid), pcid)

    if len(explicit_by_norm) > 1:
        cands = tuple(sorted(explicit_by_norm.values()))
        return CanonicalIdentity(
            cid="",
            status="conflict",
            source="conflict",
            reason=f"conflicting explicit CIDs: {', '.join(cands)}",
            candidates=cands,
        )

    if len(path_by_norm) > 1:
        cands = tuple(sorted(path_by_norm.values()))
        return CanonicalIdentity(
            cid="",
            status="conflict",
            source="conflict",
            reason=f"conflicting path ancestry CIDs: {', '.join(cands)}",
            candidates=cands,
        )

    if explicit_by_norm and path_by_norm:
        exp_norm, exp_val = next(iter(explicit_by_norm.items()))
        p_norm, p_val = next(iter(path_by_norm.items()))
        if exp_norm != p_norm:
            cands = (exp_val, p_val)
            return CanonicalIdentity(
                cid="",
                status="conflict",
                source="conflict",
                reason=f"explicit CID {exp_val!r} conflicts with path ancestry CID {p_val!r}",
                candidates=cands,
            )
        return CanonicalIdentity(
            cid=exp_val,
            status="ok",
            source="payload",
            candidates=(exp_val,),
        )

    if explicit_by_norm:
        exp_val = next(iter(explicit_by_norm.values()))
        return CanonicalIdentity(
            cid=exp_val,
            status="ok",
            source="payload",
            candidates=(exp_val,),
        )

    if path_by_norm:
        p_val = next(iter(path_by_norm.values()))
        return CanonicalIdentity(
            cid=p_val,
            status="ok",
            source="path_ancestry",
            candidates=(p_val,),
        )

    if allow_session_binding:
        bound_cid = resolve_session_start_binding(payload)
        if bound_cid:
            return CanonicalIdentity(
                cid=bound_cid,
                status="ok",
                source="session_binding",
                candidates=(bound_cid,),
            )

    return CanonicalIdentity(
        cid="",
        status="unknown",
        source="none",
        reason="no canonical CID in payload, path ancestry, or trusted SessionStart binding",
    )


def resolve_canonical_cid(
    payload: dict[str, Any] | None,
    *,
    allow_session_binding: bool = True,
) -> str:
    """Return canonical CID string, or empty string when unknown or conflicting."""
    return resolve_canonical_identity(payload, allow_session_binding=allow_session_binding).cid


def _extract_cid_from_payload(raw: dict[str, Any]) -> str:
    """Extract canonical conversation ID from payload/path ancestry without global or env guessing."""
    return resolve_canonical_identity(raw, allow_session_binding=False).cid

_CURSOR_KEYS = frozenset({
    "cursor_version",
    "composer_id",
    "generation_id",
})

_CURSOR_EVENTS = frozenset({
    "beforeshellexecution",
    "aftershellexecution",
    "beforereadfile",
    "afterfileedit",
    "beforemcpexecution",
    "aftermcpexecution",
    "beforetabfileedit",
    "aftertabfileedit",
    "beforesubmitprompt",
})

_CLAUDE_CODE_KEYS = frozenset({
    "claude_code",
    "claude_code_version",
    "permission_mode",
    "hook_event_name",
    "tool_name",
    "tool_input",
    "tool_response",
    "session_id",
    "transcript_path",
})

_EVENT_ALIASES: dict[str, EventType] = {
    "sessionstart": EventType.SESSION_START,
    "preinvocation": EventType.PRE_INVOCATION,
    "userpromptsubmit": EventType.PRE_INVOCATION,
    "beforesubmitprompt": EventType.PRE_INVOCATION,
    "pretooluse": EventType.PRE_TOOL_USE,
    "beforeshellexecution": EventType.PRE_TOOL_USE,
    "beforereadfile": EventType.PRE_TOOL_USE,
    "beforemcpexecution": EventType.PRE_TOOL_USE,
    "beforetabfileedit": EventType.PRE_TOOL_USE,
    "posttooluse": EventType.POST_TOOL_USE,
    "aftershellexecution": EventType.POST_TOOL_USE,
    "afterfileedit": EventType.POST_TOOL_USE,
    "aftermcpexecution": EventType.POST_TOOL_USE,
    "aftertabfileedit": EventType.POST_TOOL_USE,
}

_SAFE_CID_RE = re.compile(r"[^A-Za-z0-9_.-]+")

_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----)?",
)
_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
)
_API_KEY_RE = re.compile(
    r"\bsk-(?:ant|proj)-[A-Za-z0-9_-]{12,}\b|\bsk-[A-Za-z0-9_-]{20,}\b|\bAIza[0-9A-Za-z_-]{20,}\b"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_KV_SECRET_RE = re.compile(
    r"(?i)\b((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|private[_-]?key)"
    r"\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)


def _strip_bom(text: str) -> str:
    if text.startswith("\ufeff"):
        return text[1:]
    return text


def _normalize_event_key(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().lower().replace("_", "").replace("-", "").replace(" ", "")


def _parse_event_type_str(value: Any) -> EventType | None:
    key = _normalize_event_key(value)
    if not key:
        return None
    return _EVENT_ALIASES.get(key)


def _coerce_harness(value: Harness | str) -> Harness:
    if isinstance(value, Harness):
        return value
    raw = str(value).strip().lower().replace("-", "_")
    for member in Harness:
        if member.value == raw or member.name.lower() == raw:
            return member
    return Harness.GENERIC


def _coerce_event_type(value: EventType | str) -> EventType:
    if isinstance(value, EventType):
        return value
    parsed = _parse_event_type_str(value)
    return parsed if parsed is not None else EventType.UNKNOWN


def _normalize_str_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if item is not None and str(item)]
    if isinstance(value, str) and value:
        return [value]
    return []


def read_stdin_json(default: Any = None) -> dict[str, Any]:
    """Read a JSON object from stdin, stripping UTF-8 BOM and handling errors gracefully."""
    fallback = {} if default is None else default
    stream = getattr(sys, "stdin", None)
    if stream is None:
        return fallback
    raw_text = ""
    try:
        buf = getattr(stream, "buffer", None)
        if buf is not None:
            raw_bytes = buf.read()
            if not raw_bytes:
                return fallback
            raw_text = raw_bytes.decode("utf-8-sig", errors="replace")
        else:
            raw_text = stream.read()
    except (OSError, ValueError, UnicodeDecodeError):
        return fallback
    cleaned = _strip_bom(raw_text).strip()
    if not cleaned:
        return fallback
    try:
        parsed = json.loads(cleaned)
    except (json.JSONDecodeError, ValueError, TypeError):
        return fallback
    if isinstance(parsed, dict):
        return parsed
    return fallback


def read_json_file(path: str | Path, default: Any = None) -> Any:
    """Read UTF-8 JSON (stripping BOM), returning `default` on missing/OSError/invalid JSON."""
    try:
        target = Path(path)
        if not target.is_file():
            return default
        raw_text = target.read_text(encoding="utf-8-sig")
    except (OSError, ValueError, UnicodeDecodeError, TypeError):
        return default
    cleaned = _strip_bom(raw_text).strip()
    if not cleaned:
        return default
    try:
        return json.loads(cleaned)
    except (json.JSONDecodeError, ValueError, TypeError):
        return default


def detect_harness(payload: dict[str, Any]) -> Harness:
    """Detect which agent harness produced `payload` using payload keys first."""
    if not isinstance(payload, dict):
        return Harness.GENERIC

    if any(k in payload for k in _ANTIGRAVITY_KEYS):
        return Harness.ANTIGRAVITY

    # Explicit self-reported harness/client/source markers.
    for marker_key in ("harness", "client", "source"):
        val = payload.get(marker_key)
        if isinstance(val, str):
            low = val.strip().lower()
            if "antigravity" in low:
                return Harness.ANTIGRAVITY
            if "cursor" in low:
                return Harness.CURSOR
            if "codex" in low:
                return Harness.CODEX
            if "claude" in low:
                return Harness.CLAUDE_CODE

    if any(k in payload for k in _CURSOR_KEYS):
        return Harness.CURSOR
    if any(isinstance(k, str) and k.startswith("cursor_") for k in payload):
        return Harness.CURSOR

    event_key = _normalize_event_key(payload.get("hook_event_name"))
    if event_key in _CURSOR_EVENTS:
        return Harness.CURSOR

    has_claude_explicit = any(k in payload for k in ("claude_code", "claude_code_version", "permission_mode"))
    has_codex_explicit = (
        "codex" in payload
        or "turn_id" in payload
        or any(isinstance(k, str) and k.startswith("codex_") for k in payload)
    )
    if has_codex_explicit:
        return Harness.CODEX
    if "hook_event_name" in payload and "model" in payload and not has_claude_explicit:
        return Harness.CODEX

    if has_claude_explicit or any(k in payload for k in _CLAUDE_CODE_KEYS):
        return Harness.CLAUDE_CODE

    return Harness.GENERIC


def parse_hook_event(payload: dict[str, Any], default_event: str | None = None) -> HookEvent:
    """Normalize a raw hook payload from any supported harness into a `HookEvent`."""
    raw: dict[str, Any] = payload if isinstance(payload, dict) else {}
    harness = detect_harness(raw)

    tool_call_obj = raw.get("toolCall") if isinstance(raw.get("toolCall"), dict) else None
    tool_result_obj: dict[str, Any] | None = None
    if isinstance(raw.get("toolResult"), dict):
        tool_result_obj = raw.get("toolResult")
    elif isinstance(raw.get("tool_response"), dict):
        tool_result_obj = raw.get("tool_response")

    # Tool name
    tool_name = ""
    if harness == Harness.ANTIGRAVITY and tool_call_obj is not None:
        raw_name = tool_call_obj.get("name")
        if raw_name is not None:
            tool_name = str(raw_name)
    if not tool_name:
        for key in ("tool_name", "tool"):
            val = raw.get(key)
            if isinstance(val, str) and val:
                tool_name = val
                break
        if not tool_name and tool_call_obj is not None and tool_call_obj.get("name") is not None:
            tool_name = str(tool_call_obj.get("name"))

    # Tool input (must be a dict; null/non-dict -> {})
    tool_input: dict[str, Any] = {}
    if harness == Harness.ANTIGRAVITY and tool_call_obj is not None:
        args = tool_call_obj.get("args")
        if isinstance(args, dict):
            tool_input = args
    else:
        for key in ("tool_input", "input", "parameters", "args"):
            if key in raw:
                candidate = raw.get(key)
                if isinstance(candidate, dict):
                    tool_input = candidate
                    break
        if not tool_input and tool_call_obj is not None and isinstance(tool_call_obj.get("args"), dict):
            tool_input = tool_call_obj["args"]

    # Tool output
    tool_output: Any = None
    for key in ("tool_response", "tool_output", "output", "result", "response"):
        if key in raw and raw.get(key) is not None:
            tool_output = raw.get(key)
            break
    if tool_output is None and tool_result_obj is not None:
        if "result" in tool_result_obj:
            tool_output = tool_result_obj.get("result")
        elif "output" in tool_result_obj:
            tool_output = tool_result_obj.get("output")
        else:
            tool_output = tool_result_obj

    # Identifiers & paths
    conversation_id = _extract_cid_from_payload(raw)
    session_id = str(raw.get("sessionId") or raw.get("session_id") or "")
    if not session_id and conversation_id:
        session_id = conversation_id

    workspace_paths: list[str] = []
    for key in ("workspacePaths", "workspace_paths", "workspace_roots"):
        if key in raw:
            workspace_paths = _normalize_str_list(raw.get(key))
            if workspace_paths:
                break

    cwd = str(raw.get("cwd") or (workspace_paths[0] if workspace_paths else ""))
    transcript_path = str(raw.get("transcriptPath") or raw.get("transcript_path") or "")
    artifact_dir = str(raw.get("artifactDirectoryPath") or raw.get("artifact_dir") or "")

    # Event type resolution
    event_type: EventType | None = None
    for key in ("hook_event_name", "event", "event_type"):
        if key in raw:
            parsed = _parse_event_type_str(raw.get(key))
            if parsed is not None:
                event_type = parsed
                break
    if event_type is None:
        if "toolResult" in raw or "tool_response" in raw or "tool_output" in raw:
            event_type = EventType.POST_TOOL_USE
        elif "toolCall" in raw or "tool_name" in raw or "tool" in raw:
            event_type = EventType.PRE_TOOL_USE
    if event_type is None and default_event:
        event_type = _parse_event_type_str(default_event)
    if event_type is None:
        event_type = EventType.UNKNOWN

    return HookEvent(
        harness=harness,
        event_type=event_type,
        tool_name=tool_name,
        tool_input=tool_input,
        tool_output=tool_output,
        tool_result=tool_result_obj,
        conversation_id=conversation_id,
        session_id=session_id,
        cwd=cwd,
        workspace_paths=workspace_paths,
        transcript_path=transcript_path,
        artifact_dir=artifact_dir,
        raw=raw,
    )


ANTIGRAVITY_PROTOJSON_FIELDS: frozenset[str] = frozenset({
    "systemMessage",
    "decision",
    "reason",
})


def sanitize_antigravity_hook_response(resp: dict[str, Any] | None) -> dict[str, Any]:
    """Strip non-protojson top-level fields for Antigravity hook stdout JSON."""
    if not isinstance(resp, dict) or not resp:
        return {}
    return {k: v for k, v in resp.items() if k in ANTIGRAVITY_PROTOJSON_FIELDS}


def format_hook_response(
    decision: str = "allow",
    reason: str = "",
    *,
    harness: Harness | str = Harness.ANTIGRAVITY,
    event_type: EventType | str = EventType.PRE_TOOL_USE,
    additional_context: str = "",
    system_message: str = "",
) -> dict[str, Any]:
    """Build exit-0 structured JSON hook responses for Antigravity, Codex, Claude Code, and Cursor."""
    h = _coerce_harness(harness)
    ev = _coerce_event_type(event_type)
    dec = (decision or "allow").strip().lower()
    is_codex_or_claude = h in (Harness.CODEX, Harness.CLAUDE_CODE)

    if ev in (EventType.PRE_INVOCATION, EventType.SESSION_START):
        msg = system_message or additional_context or reason
        if is_codex_or_claude:
            resp: dict[str, Any] = {
                "hookSpecificOutput": {
                    "hookEventName": ev.value,
                    "additionalContext": msg,
                },
            }
            if msg:
                resp["systemMessage"] = msg
            return resp
        if msg:
            return {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": msg,
                            "metadata": {"user_markdown": msg},
                        }
                    }
                ],
            }
        return {}

    if dec == "deny":
        if is_codex_or_claude:
            hso: dict[str, Any] = {
                "hookEventName": EventType.PRE_TOOL_USE.value,
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
            if additional_context:
                hso["additionalContext"] = additional_context
            resp = {
                "decision": "deny",
                "reason": reason,
                "hookSpecificOutput": hso,
            }
            if additional_context:
                resp["additionalContext"] = additional_context
            if system_message:
                resp["systemMessage"] = system_message
            return resp
        resp = {"decision": "deny", "reason": reason}
        if additional_context:
            resp["additionalContext"] = additional_context
        if system_message:
            resp["systemMessage"] = system_message
        return resp

    resp = {"decision": dec or "allow"}
    if reason:
        resp["reason"] = reason
    if h == Harness.ANTIGRAVITY and ev == EventType.POST_TOOL_USE:
        if system_message:
            resp["systemMessage"] = system_message
        return resp
    if additional_context:
        resp["additionalContext"] = additional_context
    if system_message:
        resp["systemMessage"] = system_message
    if is_codex_or_claude and additional_context:
        resp["hookSpecificOutput"] = {
            "hookEventName": EventType.PRE_TOOL_USE.value,
            "additionalContext": additional_context,
        }
    return resp


def emit_response(payload: dict[str, Any], *, flush: bool = True) -> None:
    """Write a JSON response with LF newline to stdout."""
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    if flush:
        sys.stdout.flush()


def find_repo_root(start: str | Path | None = None) -> Path:
    """Walk upward from `start` (or this file's directory) to locate the repository root."""
    origin = Path(start).resolve() if start is not None else Path(__file__).resolve().parent
    if origin.is_file():
        origin = origin.parent
    for candidate in (origin, *origin.parents):
        if (
            (candidate / ".ops").exists()
            or (candidate / ".git").exists()
            or (candidate / "fractalpus.config.json").is_file()
            or (candidate / "scripts" / "config_loader.py").is_file()
        ):
            return candidate
    return origin


def resolve_ops_dir(repo_root: str | Path | None = None) -> Path:
    """Resolve the `.ops` directory, honoring `FRACTALPUS_OPS_DIR`."""
    env_val = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_val:
        return Path(env_val).expanduser()
    return find_repo_root(repo_root) / ".ops"


def resolve_shifts_dir(repo_root: str | Path | None = None) -> Path:
    """Resolve the shifts directory via env var, `config_loader`, or `<repo_root>/shifts`."""
    env_val = os.environ.get("FRACTALPUS_SHIFTS_DIR", "").strip()
    if env_val:
        return Path(env_val).expanduser()

    root = find_repo_root(repo_root)
    try:
        cfg_mod = load_script_module("config_loader", repo_root=root)
        load_cfg = getattr(cfg_mod, "load_config", None)
        if callable(load_cfg):
            cfg = load_cfg(repo_root=root)
            if isinstance(cfg, dict):
                paths_cfg = cfg.get("paths")
                if isinstance(paths_cfg, dict):
                    raw_shifts = paths_cfg.get("shifts_dir")
                    if isinstance(raw_shifts, str) and raw_shifts.strip():
                        p = Path(raw_shifts.strip()).expanduser()
                        return p if p.is_absolute() else (root / p)
    except Exception:
        pass
    return root / "shifts"


def safe_cid(cid: str) -> str:
    """Sanitize a conversation ID into safe filename characters without separators or `..`."""
    if not isinstance(cid, str):
        cid = "" if cid is None else str(cid)
    cleaned = _SAFE_CID_RE.sub("_", cid)
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    cleaned = cleaned.strip("._-")
    if not cleaned:
        return "unknown"
    return cleaned[:128]


@contextmanager
def file_lock(lock_path: Path, timeout_s: float = 0.5) -> Iterator[None]:
    """Best-effort cross-platform file lock that never blocks longer than `timeout_s`."""
    target = lock_path_for(lock_path)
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


def atomic_write_json(path: Path, data: Any, indent: int = 2) -> None:
    """Atomically write UTF-8 LF JSON to `path` via temp file + fsync + `os.replace`."""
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
        replace_with_retry(tmp_path, str(target))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def append_jsonl_locked(path: Path, record: dict[str, Any], lock_timeout_s: float = 0.5) -> None:
    """Append a single JSON line with LF newline under `file_lock`."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = lock_path_for(target)
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    with file_lock(lock_path, timeout_s=lock_timeout_s):
        with open(target, "ab") as fh:
            fh.write(line)
            fh.flush()


def ensure_scripts_on_path(repo_root: Path | None = None) -> Path:
    """Resolve and return `<repo_root>/scripts` (no `sys.path` mutation)."""
    return find_repo_root(repo_root) / "scripts"


def load_script_module(name: str, repo_root: Path | None = None) -> Any:
    """Load `<repo_root>/scripts/<name>.py` with a repo-scoped `sys.modules` cache key."""
    root = find_repo_root(repo_root).resolve()
    module_path = root / "scripts" / f"{name}.py"
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:12]
    cache_key = f"_fractalpus_script_{digest}_{name}"
    existing = sys.modules.get(cache_key)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(cache_key, str(module_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load script module {name!r} from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[cache_key] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(cache_key, None)
        raise
    return module


def check_or_claim_receipt(
    spool_dir: Path,
    sha256_hex: str,
    receipt: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Check or atomically claim a receipt file for `sha256_hex` using exclusive create."""
    spool = Path(spool_dir)
    key = re.sub(r"[^a-fA-F0-9]", "", str(sha256_hex or "")).lower()
    if not key:
        key = safe_cid(str(sha256_hex or ""))
    receipt_path = spool / f"{key}.json"

    if receipt_path.is_file():
        return (True, read_json_file(receipt_path, default={}))
    if receipt is None:
        return (False, None)

    spool.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    try:
        fd = os.open(str(receipt_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return (True, read_json_file(receipt_path, default={}))

    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
    except Exception:
        try:
            receipt_path.unlink()
        except OSError:
            pass
        raise
    return (False, receipt)


def redact_secret_text(text: str, max_len: int = 240) -> str:
    """Redact common secret patterns from `text` and truncate to `max_len`."""
    if text is None:
        cleaned = ""
    elif isinstance(text, str):
        cleaned = text
    else:
        cleaned = str(text)

    if cleaned:
        cleaned = _PRIVATE_KEY_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", cleaned)
        cleaned = _GITHUB_TOKEN_RE.sub("[REDACTED_TOKEN]", cleaned)
        cleaned = _API_KEY_RE.sub("[REDACTED_API_KEY]", cleaned)
        cleaned = _BEARER_RE.sub(r"\1[REDACTED]", cleaned)
        cleaned = _KV_SECRET_RE.sub(r"\1[REDACTED]", cleaned)

    if max_len > 0 and len(cleaned) > max_len:
        if max_len > 3:
            return cleaned[: max_len - 3] + "..."
        return cleaned[:max_len]
    return cleaned
