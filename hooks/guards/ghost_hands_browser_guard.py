"""Pure-stdlib PreToolUse guard cell steering browser subagents to Ghost Hands.

Intercepts ``invoke_subagent`` / ``agent`` / ``task`` calls targeting the
built-in ``browser`` subagent when Ghost Hands (``ghost_hands.enabled``,
falling back silently to legacy ``cul.enabled``) is enabled in config.

NOTE: Intentionally does NOT call ``@register_guard``. It is invoked directly
by ``hooks/guards/autonomic_organ_bypass_guard.py`` so it runs on both the
post-native S0 allow path and the pure-Python fallback path without double
invocation and while preserving advisory allows.

Pure Python 3.10+ stdlib only. ZERO ``fractalpus.*`` imports (passes
``python -I -S -B`` isolation canary). LF line endings. Fail-open on errors.
"""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import re
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_HOOKS_DIR = Path(__file__).resolve().parent.parent

_SCHEMA_VERSION = "1.0"
_FALLBACK_MARKER_TAG = "[GHOST-HANDS-FALLBACK-LOGGED]"
_MIN_FALLBACK_REASON_LEN = 12
_MAX_REASON_LEN = 300

WATCHED_TOOLS: frozenset[str] = frozenset({
    "invoke_subagent",
    "agent",
    "task",
})

_SUBAGENT_TYPE_KEYS: tuple[str, ...] = (
    "TypeName",
    "type_name",
    "subagent_type",
    "subagentType",
)

_PROMPT_ARG_KEYS: tuple[str, ...] = (
    "Prompt",
    "prompt",
)

_WS_ROOT_KEYS: tuple[str, ...] = (
    "cwd",
    "workspace",
    "workspace_root",
    "workspaceRoot",
    "workingDirectory",
    "working_directory",
)

_FALLBACK_REASON_RE = re.compile(
    r"\[GHOST_HANDS_FALLBACK_REASON\s*:\s*([^\]]*)\]",
    re.IGNORECASE,
)

_HOOK_ENVELOPE_MOD: Any = None


def _get_hook_envelope() -> Any:
    """Lazily load ``hooks/_hook_envelope.py`` under package or standalone execution."""
    global _HOOK_ENVELOPE_MOD
    if _HOOK_ENVELOPE_MOD is not None:
        return _HOOK_ENVELOPE_MOD
    if __package__:
        try:
            from ._context import _hook_envelope as env_mod

            _HOOK_ENVELOPE_MOD = env_mod
            return env_mod
        except Exception:
            pass
    existing = sys.modules.get("_hook_envelope")
    if existing is not None:
        _HOOK_ENVELOPE_MOD = existing
        return existing
    path = _HOOKS_DIR / "_hook_envelope.py"
    spec = importlib.util.spec_from_file_location("_hook_envelope", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load _hook_envelope from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_hook_envelope"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_hook_envelope", None)
        raise
    _HOOK_ENVELOPE_MOD = mod
    return mod


def _coerce_harness_enum(env: Any, harness_str: str) -> Any:
    low = str(harness_str or "").strip().lower()
    if low == "antigravity":
        return env.Harness.ANTIGRAVITY
    if low == env.Harness.CLAUDE_CODE.value:
        return env.Harness.CLAUDE_CODE
    return env.Harness.CODEX


def _format_deny(reason: str, harness_str: str) -> dict[str, Any]:
    env = _get_hook_envelope()
    target = _coerce_harness_enum(env, harness_str)
    return env.format_hook_response(
        decision="deny",
        reason=reason,
        harness=target,
        event_type=env.EventType.PRE_TOOL_USE,
    )


def _format_fallback_allow(message: str, harness_str: str) -> dict[str, Any]:
    env = _get_hook_envelope()
    target = _coerce_harness_enum(env, harness_str)
    return env.format_hook_response(
        decision="allow",
        harness=target,
        event_type=env.EventType.PRE_TOOL_USE,
        additional_context=message,
        system_message=message,
    )


def _normalize_tool_base(tool_name: Any) -> str:
    norm = str(tool_name or "").strip().lower()
    return norm.rsplit(":", 1)[-1].rsplit("/", 1)[-1]


def _extract_tool_and_harness(
    payload: dict[str, Any],
    event: Any | None = None,
) -> tuple[str, dict[str, Any], str, str]:
    """Return ``(tool_name, tool_args, harness_str, conversation_id)``."""
    env = _get_hook_envelope()
    ev = event if event is not None else env.parse_hook_event(payload)
    if isinstance(payload.get("toolCall"), dict):
        harness_str = "antigravity"
    elif getattr(ev, "harness", None) in (env.Harness.CODEX, env.Harness.CLAUDE_CODE):
        harness_str = ev.harness.value
    elif "tool_name" in payload or "tool" in payload:
        harness_str = "codex_or_generic"
    else:
        harness_str = "antigravity"

    args = getattr(ev, "tool_input", None)
    if not isinstance(args, dict):
        args = {}
    if not args and isinstance(payload.get("input"), dict) and payload["input"]:
        args = payload["input"]
    tool_name = str(getattr(ev, "tool_name", "") or "")
    cid = str(
        getattr(ev, "conversation_id", "")
        or getattr(ev, "session_id", "")
        or payload.get("conversationId")
        or payload.get("conversation_id")
        or payload.get("session_id")
        or payload.get("sessionId")
        or ""
    )
    return (tool_name, args, harness_str, cid)


def _resolve_explicit_ws_root(
    payload: dict[str, Any],
    tool_args: dict[str, Any] | None = None,
    event: Any | None = None,
) -> Path | None:
    """Return explicit workspace root from payload/args/event, or None if unspecified."""
    if isinstance(tool_args, dict):
        for key in ("cwd", "Cwd", "workingDirectory", "working_directory"):
            val = tool_args.get(key)
            if isinstance(val, str) and val.strip():
                return Path(val.strip())

    for key in _WS_ROOT_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return Path(val.strip())

    for list_key in ("workspacePaths", "workspace_paths", "workspace_roots"):
        vals = payload.get(list_key)
        if isinstance(vals, list) and vals:
            first = vals[0]
            if isinstance(first, str) and first.strip():
                return Path(first.strip())

    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        for key in ("cwd", "Cwd", "workingDirectory", "working_directory"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return Path(val.strip())

    if event is not None:
        ev_cwd = getattr(event, "cwd", "")
        if isinstance(ev_cwd, str) and ev_cwd.strip():
            return Path(ev_cwd.strip())
        ev_ws = getattr(event, "workspace_paths", None)
        if isinstance(ev_ws, list) and ev_ws:
            first = ev_ws[0]
            if isinstance(first, str) and first.strip():
                return Path(first.strip())

    return None


def _resolve_effective_ops_dir(
    ws_root: Path | None,
    explicit_ops_dir: Path | None,
) -> Path | None:
    if explicit_ops_dir is not None:
        return Path(explicit_ops_dir)
    if ws_root is not None:
        return ws_root / ".ops"
    return _REPO_ROOT / ".ops"


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _lookup_nested_bool(data: dict[str, Any], section: str, key: str) -> bool | None:
    sec = data.get(section)
    if isinstance(sec, dict):
        val = sec.get(key)
        if isinstance(val, bool):
            return val
    return None


def _is_ghost_hands_guard_enabled(
    *,
    repo_root: Path,
    ws_root: Path | None,
    ops_dir: Path | None,
) -> bool:
    """Resolve ``ghost_hands.enabled`` / ``cul.enabled`` across config precedence.

    Precedence (highest to lowest) for each flag independently:
      1. ``<ws_root>/.ops/fractalpus.local.json``
      2. ``<ws_root>/.ops/fractalpus.json``
      3. ``<ops_dir>/fractalpus.local.json`` (if distinct from ws ``.ops``)
      4. ``<ops_dir>/fractalpus.json`` (if distinct from ws ``.ops``)
      5. ``<repo_root>/.ops/fractalpus.local.json``
      6. ``<repo_root>/.ops/fractalpus.json``
      7. ``<repo_root>/fractalpus.config.json``
      8. Default: ``ghost_hands.enabled = False``, ``cul.enabled = True``

    Enabled iff ``bool(ghost_hands_enabled) or bool(cul_enabled)``.
    """
    candidates: list[Path] = []
    if ws_root is not None:
        candidates.append(ws_root / ".ops" / "fractalpus.local.json")
        candidates.append(ws_root / ".ops" / "fractalpus.json")
    if ops_dir is not None:
        candidates.append(ops_dir / "fractalpus.local.json")
        candidates.append(ops_dir / "fractalpus.json")
    candidates.append(repo_root / ".ops" / "fractalpus.local.json")
    candidates.append(repo_root / ".ops" / "fractalpus.json")
    candidates.append(repo_root / "fractalpus.config.json")

    seen: set[str] = set()
    ghost_hands_enabled: bool | None = None
    cul_enabled: bool | None = None

    for path in candidates:
        try:
            norm_key = str(path.resolve(strict=False))
        except OSError:
            norm_key = str(path)
        if norm_key in seen:
            continue
        seen.add(norm_key)

        data = _read_json_dict(path)
        if data is None:
            continue

        if ghost_hands_enabled is None:
            ghost_hands_enabled = _lookup_nested_bool(data, "ghost_hands", "enabled")
        if cul_enabled is None:
            cul_enabled = _lookup_nested_bool(data, "cul", "enabled")

        if ghost_hands_enabled is not None and cul_enabled is not None:
            break

    eff_ghost = False if ghost_hands_enabled is None else ghost_hands_enabled
    eff_cul = True if cul_enabled is None else cul_enabled
    return bool(eff_ghost or eff_cul)


def _is_browser_subagent(tool_args: dict[str, Any]) -> bool:
    for key in _SUBAGENT_TYPE_KEYS:
        val = tool_args.get(key)
        if isinstance(val, str) and val.strip().lower() == "browser":
            return True
    return False


def _extract_fallback_reason(tool_args: dict[str, Any]) -> str | None:
    """Return raw trimmed reason inside ``[GHOST_HANDS_FALLBACK_REASON: ...]`` or None."""
    for key in _PROMPT_ARG_KEYS:
        val = tool_args.get(key)
        if isinstance(val, str) and val:
            match = _FALLBACK_REASON_RE.search(val)
            if match is not None:
                return match.group(1).strip()
    return None


def _sanitize_reason(reason: str) -> str:
    single = " ".join(reason.splitlines()).strip()
    try:
        env = _get_hook_envelope()
        return str(env.redact_secret_text(single, max_len=_MAX_REASON_LEN))
    except Exception:
        return "[redaction-unavailable]"


def _append_capability_gap_log(
    ops_dir: Path | None,
    *,
    tool_name: str,
    reason: str,
    conversation_id: str,
) -> bool:
    """Append one JSONL record to ``<ops_dir>/capability_gaps.jsonl`` if ``ops_dir`` exists.

    Returns ``True`` iff the record was actually written to disk.
    """
    if ops_dir is None or not ops_dir.is_dir():
        return False
    record = {
        "schema_version": _SCHEMA_VERSION,
        "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "surface": "ghost_hands_browser_guard",
        "tool_name": tool_name,
        "target": "browser",
        "matched_kind": "browser_subagent_fallback",
        "matched_organs": ["cul", "ghost_hands"],
        "reason": reason,
        "conversation_id": conversation_id,
    }
    log_path = ops_dir / "capability_gaps.jsonl"
    try:
        env = _get_hook_envelope()
        env.append_jsonl_locked(log_path, record)
        return True
    except Exception:
        try:
            line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
            with open(log_path, "ab") as fh:
                fh.write(line)
                fh.flush()
            return True
        except Exception:
            return False


def _build_deny_reason(*, short_reason: bool) -> str:
    msg = (
        "[GHOST-HANDS-BROWSER-GUARD] Blocked built-in `browser` subagent call because "
        "Ghost Hands is enabled. Use the faster, parallel Ghost Hands organ instead: "
        "`fractalpus hands multitab` (multi-tab browsing), "
        "`fractalpus hands web-rag` (web extraction/RAG), or "
        "`GhostHands().browse_swarm(..., mode=\"auto_dual\")` (programmatic swarm). "
        "For genuine Tier-B/webview-only cases (e.g. interactive user-pane OAuth login or "
        "payment), include an audited escape hatch in `Prompt`: "
        "`[GHOST_HANDS_FALLBACK_REASON: <concrete Tier-B/webview-only reason >= 12 chars>]`."
    )
    if short_reason:
        msg += (
            f" Provided fallback reason is too short "
            f"(minimum {_MIN_FALLBACK_REASON_LEN} characters)."
        )
    return msg


def evaluate_pre_tool_use(
    payload: dict[str, Any],
    event: Any | None = None,
    *,
    repo_root: Path | None = None,
    ops_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Evaluate a PreToolUse payload for built-in ``browser`` subagent invocations.

    Returns:
      - ``None`` when allowed without advisory (non-watched tool, non-browser subagent,
        or opted out via config).
      - Harness-formatted ``deny`` dict when blocked.
      - Harness-formatted ``allow`` dict with ``[GHOST-HANDS-FALLBACK-LOGGED]`` on valid
        audited escape hatch.
    """
    try:
        if not isinstance(payload, dict):
            return None

        tool_name, tool_args, harness_str, conversation_id = _extract_tool_and_harness(payload, event)
        if _normalize_tool_base(tool_name) not in WATCHED_TOOLS:
            return None
        if not _is_browser_subagent(tool_args):
            return None

        resolved_repo_root = Path(repo_root).resolve() if repo_root is not None else _REPO_ROOT.resolve()
        ws_root = _resolve_explicit_ws_root(payload, tool_args, event)
        effective_ops_dir = _resolve_effective_ops_dir(ws_root, ops_dir)

        if not _is_ghost_hands_guard_enabled(
            repo_root=resolved_repo_root,
            ws_root=ws_root,
            ops_dir=effective_ops_dir,
        ):
            return None

        fallback_reason = _extract_fallback_reason(tool_args)
        if fallback_reason is not None and len(fallback_reason) >= _MIN_FALLBACK_REASON_LEN:
            safe_reason = _sanitize_reason(fallback_reason)
            logged = _append_capability_gap_log(
                effective_ops_dir,
                tool_name=tool_name,
                reason=safe_reason,
                conversation_id=conversation_id,
            )
            if not logged:
                return None
            msg = (
                f"{_FALLBACK_MARKER_TAG} Allowed audited built-in `browser` subagent "
                f"fallback: {safe_reason}"
            )
            return _format_fallback_allow(msg, harness_str)

        return _format_deny(
            _build_deny_reason(short_reason=(fallback_reason is not None)),
            harness_str,
        )
    except Exception:
        return None
