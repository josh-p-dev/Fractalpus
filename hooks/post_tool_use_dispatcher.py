"""Single-process PostToolUse hook dispatcher.

Pure Python 3.10+ stdlib only, zero PYTHONPATH required, LF line endings.
Reads stdin once and runs active PostToolUse hooks in deterministic order:
  1. post_tool_use (DONE.json notifications, spool filter, reread_spool telemetry)
  2. symbol_guard_hook --event post
  3. dogfood_telemetry_hook --event post
"""
from __future__ import annotations

import importlib
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import types
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

_HOOKS_DIR = Path(__file__).resolve().parent
_MODULE_CACHE: dict[str, Any] = {}


def _ensure_hooks_package() -> None:
    if "hooks" not in sys.modules:
        hooks_pkg = types.ModuleType("hooks")
        hooks_pkg.__path__ = [str(_HOOKS_DIR)]  # type: ignore[attr-defined]
        hooks_pkg.__package__ = "hooks"
        sys.modules["hooks"] = hooks_pkg


def _load_sibling_module(name: str) -> Any:
    """Lazy-load a sibling module from `hooks/` without mutating `sys.path`."""
    cached = _MODULE_CACHE.get(name)
    if cached is not None:
        return cached
    _ensure_hooks_package()
    module_path = _HOOKS_DIR / f"{name}.py"
    cache_key = f"hooks.{name}"
    existing = sys.modules.get(cache_key)
    if existing is not None and getattr(existing, "__file__", None):
        try:
            if Path(existing.__file__).resolve() == module_path.resolve():
                _MODULE_CACHE[name] = existing
                return existing
        except OSError:
            pass
    if not module_path.is_file():
        raise FileNotFoundError(str(module_path))
    spec = importlib.util.spec_from_file_location(cache_key, str(module_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load sibling hook module {name!r} from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[cache_key] = module
    setattr(sys.modules["hooks"], name, module)
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(cache_key, None)
        raise
    _MODULE_CACHE[name] = module
    return module


def _get_envelope() -> Any:
    return _load_sibling_module("_hook_envelope")


def _redact_single_line(text: str, max_len: int = 220) -> str:
    try:
        env = _get_envelope()
        redacted = str(env.redact_secret_text(text, max_len=max_len))
    except Exception:
        redacted = str(text)[:max_len]
    return " ".join(redacted.splitlines()).strip()


def _log_stderr(prefix: str, detail: str) -> None:
    try:
        sys.stderr.write(f"[post_tool_use_dispatcher] {prefix}: {_redact_single_line(detail)}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _warn_degraded(hook_name: str, exc: BaseException) -> None:
    _log_stderr(f"{hook_name} degraded", f"{type(exc).__name__}: {exc}")


_POST_TOOL_USE_TOOLS: frozenset[str] = frozenset({
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "run_command",
    # Codex / external equivalents
    "write",
    "edit",
    "multiedit",
    "multi_edit",
    "apply_patch",
    "str_replace_editor",
    "create_file",
    "update_file",
    "patch_file",
    "bash",
    "execute_command",
    "shell",
    "powershell",
    "pwsh",
    "cmd",
    "exec_command",
    "terminal",
})

_SYMBOL_GUARD_TOOLS: frozenset[str] = frozenset({
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    # Codex / external equivalents
    "edit",
    "write",
    "multiedit",
    "apply_patch",
})

_TELEMETRY_TOOLS: frozenset[str] = frozenset({
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "run_command",
    # Codex / external equivalents
    "write",
    "edit",
    "multiedit",
    "apply_patch",
    "bash",
    "execute_command",
    "shell",
    "powershell",
    "pwsh",
    "cmd",
    "exec_command",
    "terminal",
})

_JIT_DISTILLER_TOOLS: frozenset[str] = frozenset({
    "run_command",
    "bash",
    "execute_command",
    "shell",
    "powershell",
    "pwsh",
    "cmd",
    "exec_command",
    "terminal",
})
_OPT_OUT_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_SPOOL_FAST_THRESHOLD_BYTES: int = 32_768
_COMPOSITION_FAST_RE = re.compile(
    r"(?:&&|\|\||;|\|)|"
    r"(?i:\b(?:git\s+(?:push|pull|merge|rebase|worktree|tag|cherry-pick)|"
    r"gh\s+(?:pr|issue|release)|fractalpus\s+(?:board|train|bus\s+retire))\b)"
)


def _payload_has_token_ci(payload: dict[str, Any], token: str) -> bool:
    """Cheap recursive string scan for a lowercase token without full JSON serialization."""
    stack: list[Any] = [payload]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            if token in cur.lower():
                return True
        elif isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, (list, tuple)):
            stack.extend(cur)
    return False


def _payload_output_byte_estimate(payload: dict[str, Any]) -> int:
    """Cheap byte-length estimate of tool output fields to skip spool filter on small outputs."""
    total = 0
    for key in ("toolResult", "tool_result", "tool_output", "tool_response", "output", "result"):
        val = payload.get(key)
        if isinstance(val, str):
            total += len(val)
        elif isinstance(val, dict):
            for skey in ("stdout", "stderr", "output", "text", "content"):
                sval = val.get(skey)
                if isinstance(sval, str):
                    total += len(sval)
    return total


def _payload_needs_post_tool_use(payload: dict[str, Any]) -> bool:
    """Return True if payload may trigger DONE.json, spool filter, or reread_spool telemetry."""
    if _payload_has_token_ci(payload, "done.json"):
        return True
    if _payload_has_token_ci(payload, "tool_spools"):
        return True
    if _payload_has_token_ci(payload, ".system_generated"):
        return True
    if _payload_output_byte_estimate(payload) >= _SPOOL_FAST_THRESHOLD_BYTES:
        return True
    return False


def _payload_needs_stop_push(payload: dict[str, Any], event: Any, env: Any) -> bool:
    """Return True only when auto-push may actually fire (Stop event or DONE.json reference)."""
    ev_type = getattr(event, "event_type", None)
    ev_val = getattr(ev_type, "value", ev_type)
    if str(ev_val or "").strip().lower() == "stop":
        return True
    return _payload_has_token_ci(payload, "done.json")


def _command_needs_composition_reflex(payload: dict[str, Any], event: Any) -> bool:
    """Return True only for chained or ops shell commands where composition reflex applies."""
    if os.environ.get("FRACTALPUS_FORCE_COMPOSITION_REFLEX", "").strip().lower() in _OPT_OUT_TRUTHY:
        return True
    raw_cmd = _extract_wal_command(payload, event)
    if not raw_cmd:
        return False
    return _COMPOSITION_FAST_RE.search(raw_cmd) is not None


def _load_hook_accelerators() -> Any | None:
    """Lazy-load ``fractalpus.intel.hook_accelerators`` (pure-stdlib, fail-open)."""
    cache_key = "hook_accelerators"
    cached = _MODULE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    mod_name = "fractalpus.intel.hook_accelerators"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        _MODULE_CACHE[cache_key] = existing
        return existing
    sibling_path = _HOOKS_DIR.parent / "fractalpus" / "intel" / "hook_accelerators.py"
    if sibling_path.is_file():
        try:
            spec = importlib.util.spec_from_file_location(mod_name, str(sibling_path))
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = module
                spec.loader.exec_module(module)
                _MODULE_CACHE[cache_key] = module
                return module
        except Exception:
            sys.modules.pop(mod_name, None)
    try:
        imported = importlib.import_module(mod_name)
        _MODULE_CACHE[cache_key] = imported
        return imported
    except Exception:
        return None


_SPOOL_MAX_READ_BYTES = 524_288
_SPOOL_HALF_READ_BYTES = 262_144
_SPOOL_URI_RE = re.compile(
    r"(?:file://[^\s\"'<>|`)\]]*\.system_generated[^\s\"'<>|`)\]]*|"
    r"[A-Za-z]:[/\\][^\s\"'<>|`)\]]*\.system_generated[^\s\"'<>|`)\]]*|"
    r"(?<!\w)/[^\s\"'<>|`)\]]*\.system_generated[^\s\"'<>|`)\]]*)",
    re.IGNORECASE,
)


def _resolve_safe_spool_path(candidate: str) -> Path | None:
    """Resolve a ``.system_generated`` URI/path strictly rejecting arbitrary host files."""
    raw = str(candidate or "").strip().strip("'\"`()[]<>")
    if not raw or ".system_generated" not in raw:
        return None
    try:
        if raw.lower().startswith("file://"):
            parsed = urlparse(raw)
            if parsed.scheme.lower() != "file":
                return None
            if parsed.netloc and parsed.netloc.lower() != "localhost":
                return None
            path_part = unquote(parsed.path or "")
            if os.name == "nt" and len(path_part) >= 3 and path_part[0] == "/" and path_part[2] == ":":
                path_part = path_part[1:]
            if not path_part:
                return None
            resolved = Path(path_part).resolve()
        else:
            resolved = Path(raw).resolve()
        if ".system_generated" not in resolved.parts:
            return None
        if not resolved.is_file():
            return None
        return resolved
    except (OSError, ValueError):
        return None


def _read_bounded_spool_file(path: Path, threshold_bytes: int) -> str:
    """Read a ``.system_generated`` spool file (head+tail bounded to 64KB) if >= threshold."""
    try:
        size = path.stat().st_size
        if size < threshold_bytes:
            return ""
        with path.open("rb") as fh:
            if size <= _SPOOL_MAX_READ_BYTES:
                return fh.read(_SPOOL_MAX_READ_BYTES).decode("utf-8", errors="replace")
            head = fh.read(_SPOOL_HALF_READ_BYTES).decode("utf-8", errors="replace")
            fh.seek(max(0, size - _SPOOL_HALF_READ_BYTES))
            tail = fh.read(_SPOOL_HALF_READ_BYTES).decode("utf-8", errors="replace")
            return f"{head}\n...[middle omitted]...\n{tail}"
    except OSError:
        return ""


def _extract_oversized_tool_text(payload: dict[str, Any], threshold_bytes: int = _SPOOL_FAST_THRESHOLD_BYTES) -> str:
    """Fast-path extraction of raw tool output text (inline or ``.system_generated`` spool)."""
    candidate_texts: list[str] = []
    for key in ("output_file", "spool_path", "outputFile", "spoolPath"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            candidate_texts.append(val.strip())

    for key in ("toolResult", "tool_result", "tool_output", "tool_response", "output", "result"):
        val = payload.get(key)
        if isinstance(val, str):
            if len(val.encode("utf-8", errors="replace")) >= threshold_bytes:
                return val
            if val.strip():
                candidate_texts.append(val)
            break
        if isinstance(val, dict):
            for skey in ("output_file", "spool_path", "outputFile", "spoolPath"):
                sval = val.get(skey)
                if isinstance(sval, str) and sval.strip():
                    candidate_texts.append(sval.strip())
            parts = [
                str(val.get(k) or "")
                for k in ("stdout", "stderr", "output", "text", "content")
                if isinstance(val.get(k), str) and val.get(k)
            ]
            if parts:
                joined = "\n".join(parts)
                if len(joined.encode("utf-8", errors="replace")) >= threshold_bytes:
                    return joined
                candidate_texts.append(joined)
            break

    seen_refs: set[str] = set()
    for text in candidate_texts:
        if ".system_generated" not in text:
            continue
        direct = _resolve_safe_spool_path(text)
        if direct is not None:
            content = _read_bounded_spool_file(direct, threshold_bytes)
            if content:
                return content
        for match in _SPOOL_URI_RE.finditer(text):
            ref = match.group(0)
            if ref in seen_refs:
                continue
            seen_refs.add(ref)
            spool_path = _resolve_safe_spool_path(ref)
            if spool_path is not None:
                content = _read_bounded_spool_file(spool_path, threshold_bytes)
                if content:
                    return content
    return ""


_URGENT_PRIORITIES: frozenset[str] = frozenset({"urgent", "high"})
_URGENT_KINDS: frozenset[str] = frozenset({"HEARTBEAT_ALERT", "BLOCKED"})
_LEGACY_URGENT_SUBJECT_TOKENS: tuple[str, ...] = ("urgent", "heartbeat", "escalat", "blocked")
_INBOX_CONTEXT_MAX_CHARS: int = 2500


def _extract_inbox_conv_id(payload: dict[str, Any], event: Any) -> str:
    """Extract conversation/session ID from payload or parsed HookEvent."""
    for candidate in (
        getattr(event, "conversation_id", ""),
        getattr(event, "session_id", ""),
        payload.get("conversation_id"),
        payload.get("conversationId"),
        payload.get("session_id"),
        payload.get("sessionId"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    for container_key in ("metadata", "context"):
        sub = payload.get(container_key)
        if isinstance(sub, dict):
            for key in ("conversation_id", "conversationId", "session_id", "sessionId"):
                val = sub.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return ""


def _resolve_inbox_dir(payload: dict[str, Any], event: Any) -> Path | None:
    """Resolve `<workspace>/.ops/bus_inbox` with zero heavy imports; returns None if absent."""
    candidates: list[str] = []
    for key in ("cwd", "workspace_root", "repo_root"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    for list_key in ("workspacePaths", "workspace_paths"):
        vals = payload.get(list_key)
        if isinstance(vals, list):
            for item in vals:
                if isinstance(item, str) and item.strip():
                    candidates.append(item.strip())
    ev_cwd = getattr(event, "cwd", "")
    if isinstance(ev_cwd, str) and ev_cwd.strip():
        candidates.append(ev_cwd.strip())
    for item in getattr(event, "workspace_paths", ()) or ():
        if isinstance(item, str) and item.strip():
            candidates.append(item.strip())

    seen: set[str] = set()
    for raw in candidates:
        if raw in seen:
            continue
        seen.add(raw)
        base = Path(raw)
        direct = base / ".ops" / "bus_inbox"
        if direct.is_dir():
            return direct
        # Walk up at most 4 levels if cwd is a nested subdirectory inside a repo.
        cur = base
        for _ in range(4):
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
            up = cur / ".ops" / "bus_inbox"
            if up.is_dir():
                return up
    return None


def _is_urgent_jsonl_record(record: dict[str, Any]) -> bool:
    env_obj = record.get("envelope") if isinstance(record.get("envelope"), dict) else record
    prio = str(env_obj.get("priority") or record.get("priority") or "").strip().lower()
    if prio in _URGENT_PRIORITIES:
        return True
    if not prio:
        kind = str(env_obj.get("kind") or record.get("kind") or "").strip().upper()
        if kind in _URGENT_KINDS:
            return True
    return False


def _is_urgent_legacy_message(data: dict[str, Any]) -> bool:
    status = str(data.get("status") or "").strip().lower()
    if status in {"delivered", "acknowledged"}:
        return False
    prio = str(data.get("priority") or "").strip().lower()
    if prio in _URGENT_PRIORITIES:
        return True
    kind = str(data.get("kind") or "").strip().upper()
    if kind in _URGENT_KINDS:
        return True
    subj = str(data.get("subject") or "").strip().lower()
    if subj and any(tok in subj for tok in _LEGACY_URGENT_SUBJECT_TOKENS):
        return True
    return False


def _atomic_write_text(path: Path, text: str) -> None:
    data = text.encode("utf-8")
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = tf.name
            tf.write(data)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, str(path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _format_urgent_jsonl_entry(record: dict[str, Any]) -> str:
    env_obj = record.get("envelope") if isinstance(record.get("envelope"), dict) else record
    prio = str(env_obj.get("priority") or record.get("priority") or "URGENT").strip().upper()
    kind = str(env_obj.get("kind") or record.get("kind") or "ALERT").strip().upper()
    sender_parts = [
        str(env_obj.get(k) or "").strip()
        for k in ("sender_role", "sender_slot", "sender_cid")
        if str(env_obj.get(k) or "").strip()
    ]
    sender = "/".join(sender_parts) if sender_parts else "bus"
    env_id = str(env_obj.get("envelope_id") or record.get("idempotency_key") or "").strip()
    msg = str(env_obj.get("message") or record.get("message") or "").strip()
    header = f"[COMMS:{prio}:{kind}] from={sender}" + (f" id={env_id}" if env_id else "")
    parts = [header]
    if msg:
        parts.append(msg)
    payload_obj = env_obj.get("payload")
    if isinstance(payload_obj, dict) and payload_obj:
        compact = json.dumps(payload_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
        if len(compact) > 320:
            compact = compact[:317] + "..."
        parts.append(f"payload={compact}")
    return " | ".join(parts)


def drain_urgent_bus_inbox(payload: dict[str, Any], event: Any | None = None) -> str:
    """Fast-path (<5ms no-op) mid-session drainer for URGENT/HIGH bus inbox envelopes.

    Drains ONLY URGENT/HIGH records from `.ops/bus_inbox/<safe_cid>.jsonl` (preserving
    NORMAL/DIGEST records intact for SessionStart/digest drain) and marks urgent legacy
    `.ops/bus_inbox/<safe_cid>_*.json` files as delivered. Fail-open on all errors.
    """
    try:
        env = _get_envelope()
        if event is None:
            event = env.parse_hook_event(payload, default_event=env.EventType.POST_TOOL_USE)
        conv_id = _extract_inbox_conv_id(payload, event)
        if not conv_id:
            return ""
        inbox_dir = _resolve_inbox_dir(payload, event)
        if inbox_dir is None:
            return ""

        safe_id = env.safe_cid(conv_id)
        jsonl_path = inbox_dir / f"{safe_id}.jsonl"
        has_jsonl = False
        try:
            st = jsonl_path.stat()
            has_jsonl = st.st_size > 0
        except OSError:
            has_jsonl = False

        legacy_prefix = f"{safe_id}_"
        legacy_files: list[Path] = []
        try:
            with os.scandir(inbox_dir) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith(legacy_prefix) and name.endswith(".json") and entry.is_file():
                        legacy_files.append(Path(entry.path))
        except OSError:
            legacy_files = []

        if not has_jsonl and not legacy_files:
            return ""

        rendered_entries: list[str] = []

        # 1. Comms v2 JSONL spool: drain ONLY URGENT/HIGH, preserve NORMAL/DIGEST.
        if has_jsonl:
            lock_path = inbox_dir / f".{jsonl_path.name}.lock"
            with env.file_lock(lock_path, timeout_s=0.5):
                try:
                    raw_text = jsonl_path.read_text(encoding="utf-8-sig")
                except OSError:
                    raw_text = ""
                if raw_text:
                    urgent_recs: list[dict[str, Any]] = []
                    remaining_lines: list[str] = []
                    seen_idem: set[str] = set()
                    for line in raw_text.splitlines():
                        stripped = line.strip()
                        if not stripped:
                            continue
                        try:
                            obj = json.loads(stripped)
                        except (json.JSONDecodeError, ValueError):
                            remaining_lines.append(line)
                            continue
                        if isinstance(obj, dict) and _is_urgent_jsonl_record(obj):
                            idem = str(
                                obj.get("idempotency_key")
                                or (
                                    obj.get("envelope", {}).get("idempotency_key")
                                    if isinstance(obj.get("envelope"), dict)
                                    else ""
                                )
                                or ""
                            )
                            if idem:
                                if idem in seen_idem:
                                    continue
                                seen_idem.add(idem)
                            urgent_recs.append(obj)
                        else:
                            remaining_lines.append(line)
                    if urgent_recs:
                        if remaining_lines:
                            _atomic_write_text(jsonl_path, "\n".join(remaining_lines) + "\n")
                        else:
                            try:
                                jsonl_path.unlink()
                            except OSError:
                                with open(jsonl_path, "wb") as fh:
                                    fh.truncate(0)
                        for rec in urgent_recs:
                            rendered_entries.append(_format_urgent_jsonl_entry(rec))

        # 2. Legacy `<safe_cid>_*.json` urgent messages.
        if legacy_files:
            legacy_files.sort(key=lambda p: p.name)
            now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            lock_path = inbox_dir / f".{safe_id}.lock"
            with env.file_lock(lock_path, timeout_s=0.5):
                for msg_path in legacy_files:
                    data = env.read_json_file(msg_path, default=None)
                    if not isinstance(data, dict) or not _is_urgent_legacy_message(data):
                        continue
                    sender = str(data.get("from") or data.get("sender") or "bus").strip()
                    subj = str(data.get("subject") or data.get("kind") or msg_path.name).strip()
                    body = str(data.get("body") or data.get("message") or "").strip()
                    entry_line = f"- [{sender}] {subj}: {body}" if body else f"- [{sender}] {subj}"
                    data["status"] = "delivered"
                    data["delivered_utc"] = now_utc
                    data["delivery_attempts"] = int(data.get("delivery_attempts") or 0) + 1
                    data["last_surfaced_utc"] = now_utc
                    data["last_surfaced_by"] = "post_tool_use_dispatcher"
                    try:
                        env.atomic_write_json(msg_path, data)
                    except OSError:
                        continue
                    rendered_entries.append(entry_line)

        if not rendered_entries:
            return ""

        prefix = "[COMMS-V2-INBOX]\n"
        body_text = "\n".join(rendered_entries)
        redacted_body = str(
            env.redact_secret_text(body_text, max_len=max(64, _INBOX_CONTEXT_MAX_CHARS - len(prefix)))
        )
        return prefix + redacted_body
    except Exception as exc:
        _warn_degraded("urgent_bus_inbox", exc)
        return ""


def _collect_post_output(
    resp: Any,
    additional_contexts: list[str],
    system_messages: list[str],
    inject_steps: list[Any],
    extras: dict[str, Any],
) -> None:
    if not isinstance(resp, dict):
        return
    ac = resp.get("additionalContext")
    if isinstance(ac, str) and ac.strip() and ac.strip() not in additional_contexts:
        additional_contexts.append(ac.strip())
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        hac = hso.get("additionalContext")
        if isinstance(hac, str) and hac.strip() and hac.strip() not in additional_contexts:
            additional_contexts.append(hac.strip())
    sm = resp.get("systemMessage")
    if isinstance(sm, str) and sm.strip() and sm.strip() not in system_messages:
        system_messages.append(sm.strip())
    steps = resp.get("injectSteps")
    if isinstance(steps, list):
        for step in steps:
            if step not in inject_steps:
                inject_steps.append(step)
    if "symbolGuard" in resp and isinstance(resp["symbolGuard"], dict):
        extras["symbolGuard"] = resp["symbolGuard"]


def _get_native_cutover() -> Any:
    return _load_sibling_module("native_cutover")


def _get_s0_cutover() -> Any | None:
    """Lazy-load `fractalpus.hooks_s0_cutover` (pure-stdlib safe, fail-open)."""
    cached = _MODULE_CACHE.get("hooks_s0_cutover")
    if cached is not None:
        return cached
    try:
        mod = importlib.import_module("fractalpus.hooks_s0_cutover")
    except Exception:
        return None
    _MODULE_CACHE["hooks_s0_cutover"] = mod
    return mod


def _try_s0_daemon_fallback(
    payload: dict[str, Any],
    event: Any,
) -> dict[str, Any] | None:
    """Fast-path IPC daemon fallback when opted-in or `<ws>/.ops/hook_daemon.json` exists."""
    if payload.get("_from_hook_daemon"):
        return None
    enabled = os.environ.get("FRACTALPUS_USE_HOOK_DAEMON", "").strip().lower() in _OPT_OUT_TRUTHY
    if not enabled:
        candidates: list[str] = []
        for key in ("cwd", "workspace_root", "repo_root"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
        for list_key in ("workspacePaths", "workspace_paths"):
            vals = payload.get(list_key)
            if isinstance(vals, list):
                for item in vals:
                    if isinstance(item, str) and item.strip():
                        candidates.append(item.strip())
        ev_cwd = getattr(event, "cwd", "")
        if isinstance(ev_cwd, str) and ev_cwd.strip():
            candidates.append(ev_cwd.strip())
        for item in getattr(event, "workspace_paths", ()) or ():
            if isinstance(item, str) and item.strip():
                candidates.append(item.strip())
        for raw in candidates:
            try:
                if (Path(raw) / ".ops" / "hook_daemon.json").is_file():
                    enabled = True
                    break
            except OSError:
                continue
    if not enabled:
        return None
    cutover = _get_s0_cutover()
    if cutover is None:
        return None
    try:
        res = cutover.dispatch_post_tool_use(
            dict(payload, _from_hook_daemon=True),
            allow_native=False,
            allow_daemon=True,
            auto_start_daemon=False,
        )
        if (
            getattr(res, "ok", False)
            and getattr(res, "backend", None) == "ipc_daemon"
            and isinstance(getattr(res, "response", None), dict)
        ):
            return res.response
    except Exception as exc:
        _warn_degraded("hooks_s0_cutover", exc)
    return None


_WAL_DEFAULT_MAX_BYTES: int = 5 * 1024 * 1024
_WAL_FILENAME: str = "trajectory_wal.jsonl"
_WAL_USER_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\]+Users[/\\]+[^/\\\s\"'<>|`]+|/Users/[^/\s\"'<>|`]+|/home/[^/\s\"'<>|`]+)",
    re.IGNORECASE,
)
_WAL_SMARTSCRIPT_RE = re.compile(
    r"\bfractalpus(?:\.exe)?\s+(?:do|smartscripts\s+run)\s+([A-Za-z0-9._:-]+)",
    re.IGNORECASE,
)
_WAL_CMD_KEYS: tuple[str, ...] = ("CommandLine", "command", "cmd", "command_line", "script")
_WAL_FALLBACK_KEYS: tuple[str, ...] = (
    "Path",
    "path",
    "TargetFile",
    "target_file",
    "file_path",
    "target",
    "toolSummary",
    "summary",
    "query",
)
_WAL_EXIT_CODE_KEYS: tuple[str, ...] = (
    "exit_code",
    "exitCode",
    "returncode",
    "return_code",
    "status_code",
    "statusCode",
)
_WAL_RESULT_CONTAINERS: tuple[str, ...] = (
    "toolResult",
    "tool_result",
    "tool_response",
    "response",
    "tool_output",
    "result",
    "output",
)
_WAL_TEXT_KEYS: tuple[str, ...] = (
    "stdout",
    "stderr",
    "output",
    "text",
    "content",
    "message",
    "error",
)
_WAL_INT_STR_RE = re.compile(r"-?\d+")
_WAL_EXIT_CODE_TEXT_RE = re.compile(
    r"(?i)(?:"
    r"(?:command|process)\s+exited\s+with\s+code\s+"
    r"|exited\s+with\s+(?:exit\s+)?(?:code|status)[:=\s]+"
    r"|exit[_ ]?code[:=\s]+"
    r"|returncode[:=\s]+"
    r")(-?\d+)"
)
_WAL_REPO_ROOT_CACHE: dict[tuple[str, ...], Path] = {}
_WAL_CWD_SCRUB_CACHE: dict[str, str] = {}


def _wal_scrub_text(text: str, env: Any, max_len: int = 2000) -> str:
    """Scrub secrets via env.redact_secret_text and mask machine-local user home paths."""
    if not text:
        return ""
    try:
        scrubbed = str(env.redact_secret_text(text, max_len=max_len))
    except Exception:
        scrubbed = str(text)[:max_len]
    return _WAL_USER_PATH_RE.sub("<USER_HOME>", scrubbed)


def _resolve_wal_repo_root(payload: dict[str, Any], event: Any) -> Path | None:
    """Resolve repo root for `.ops/trajectory_wal.jsonl` (walk up <=4 levels for .ops/.git)."""
    candidates: list[str] = []
    for key in ("workspace_root", "repo_root", "cwd"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    for list_key in ("workspacePaths", "workspace_paths"):
        vals = payload.get(list_key)
        if isinstance(vals, list):
            for item in vals:
                if isinstance(item, str) and item.strip():
                    candidates.append(item.strip())
    ev_cwd = getattr(event, "cwd", "")
    if isinstance(ev_cwd, str) and ev_cwd.strip():
        candidates.append(ev_cwd.strip())
    for item in getattr(event, "workspace_paths", ()) or ():
        if isinstance(item, str) and item.strip():
            candidates.append(item.strip())

    cache_key = tuple(candidates)
    if cache_key:
        cached = _WAL_REPO_ROOT_CACHE.get(cache_key)
        if cached is not None:
            return cached

    seen: set[str] = set()
    first_valid_dir: Path | None = None
    for raw in candidates:
        if raw in seen:
            continue
        seen.add(raw)
        try:
            base = Path(raw)
            if not base.is_dir():
                continue
            if first_valid_dir is None:
                first_valid_dir = base
            cur = base
            for _ in range(5):
                if (cur / ".ops").is_dir() or (cur / ".git").exists():
                    if len(_WAL_REPO_ROOT_CACHE) > 128:
                        _WAL_REPO_ROOT_CACHE.clear()
                    _WAL_REPO_ROOT_CACHE[cache_key] = cur
                    return cur
                parent = cur.parent
                if parent == cur:
                    break
                cur = parent
        except OSError:
            continue
    if first_valid_dir is not None and cache_key:
        if len(_WAL_REPO_ROOT_CACHE) > 128:
            _WAL_REPO_ROOT_CACHE.clear()
        _WAL_REPO_ROOT_CACHE[cache_key] = first_valid_dir
    return first_valid_dir


def _extract_wal_command(payload: dict[str, Any], event: Any) -> str:
    """Extract command string (or non-shell path/target/summary) from tool payload."""
    sources: list[dict[str, Any]] = []
    ev_input = getattr(event, "tool_input", None)
    if isinstance(ev_input, dict):
        sources.append(ev_input)
    p_input = payload.get("tool_input")
    if isinstance(p_input, dict) and p_input is not ev_input:
        sources.append(p_input)
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        tc_args = tool_call.get("arguments")
        if isinstance(tc_args, dict):
            sources.append(tc_args)

    for key in _WAL_CMD_KEYS:
        for src in sources:
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    for key in _WAL_FALLBACK_KEYS:
        for src in sources:
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _coerce_wal_exit_code(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        stripped = val.strip()
        if _WAL_INT_STR_RE.fullmatch(stripped):
            try:
                return int(stripped)
            except ValueError:
                return None
    return None


def _parse_wal_exit_code_from_text(text: str) -> int | None:
    match = _WAL_EXIT_CODE_TEXT_RE.search(text)
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _collect_wal_nested_dicts(
    root: dict[str, Any],
    *,
    max_depth: int = 4,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    queue: list[tuple[dict[str, Any], int]] = [(root, 0)]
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
            if isinstance(val, dict) and id(val) not in seen_ids:
                queue.append((val, depth + 1))
    return collected


def _extract_wal_exit_code(payload: dict[str, Any]) -> int | None:
    """Extract integer exit code from payload, nested result containers, or text output."""
    for key in _WAL_EXIT_CODE_KEYS:
        code = _coerce_wal_exit_code(payload.get(key))
        if code is not None:
            return code

    nested_containers: list[dict[str, Any]] = []
    raw_texts: list[str] = []
    for ckey in _WAL_RESULT_CONTAINERS:
        val = payload.get(ckey)
        if isinstance(val, dict):
            nested_containers.extend(_collect_wal_nested_dicts(val, max_depth=4))
        elif isinstance(val, str) and val:
            raw_texts.append(val)

    for container in nested_containers:
        for key in _WAL_EXIT_CODE_KEYS:
            code = _coerce_wal_exit_code(container.get(key))
            if code is not None:
                return code

    for text in raw_texts:
        code = _parse_wal_exit_code_from_text(text)
        if code is not None:
            return code

    for container in (payload, *nested_containers):
        for tkey in _WAL_TEXT_KEYS:
            val = container.get(tkey)
            if isinstance(val, str) and val:
                code = _parse_wal_exit_code_from_text(val)
                if code is not None:
                    return code
    return None


def _rotate_wal_tail(wal_path: Path, max_bytes: int) -> None:
    """Atomically truncate WAL to its newline-aligned tail half (Windows-safe)."""
    keep_bytes = max(1024, max_bytes // 2)
    try:
        size = wal_path.stat().st_size
        if size <= max_bytes:
            return
        with wal_path.open("rb") as fh:
            fh.seek(max(0, size - keep_bytes))
            tail = fh.read()
        nl_idx = tail.find(b"\n")
        if nl_idx != -1 and nl_idx + 1 < len(tail):
            tail = tail[nl_idx + 1 :]
        elif nl_idx != -1:
            tail = b""
    except OSError:
        return

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(wal_path.parent),
            prefix=".trajectory_wal.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = tf.name
            tf.write(tail)
            tf.flush()
        os.replace(tmp_path, str(wal_path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _record_canonical_wal(
    payload: dict[str, Any],
    event: Any,
    env: Any,
    *,
    max_bytes: int = _WAL_DEFAULT_MAX_BYTES,
) -> Path | None:
    """Append one redacted JSONL record to `<repo>/.ops/trajectory_wal.jsonl` (fail-open, <1ms)."""
    try:
        effective_max = max_bytes
        if effective_max == _WAL_DEFAULT_MAX_BYTES:
            env_cap = os.environ.get("FRACTALPUS_WAL_MAX_BYTES", "").strip()
            if env_cap:
                try:
                    parsed_cap = int(env_cap)
                    if parsed_cap > 0:
                        effective_max = parsed_cap
                except ValueError:
                    pass

        repo_root = _resolve_wal_repo_root(payload, event)
        if repo_root is None:
            return None
        wal_dir = repo_root / ".ops"
        wal_path = wal_dir / _WAL_FILENAME

        raw_cmd = _extract_wal_command(payload, event)
        raw_cwd = str(getattr(event, "cwd", "") or payload.get("cwd") or "").strip()
        scrubbed_cwd = _WAL_CWD_SCRUB_CACHE.get(raw_cwd)
        if scrubbed_cwd is None:
            scrubbed_cwd = _wal_scrub_text(raw_cwd, env, max_len=512)
            if len(_WAL_CWD_SCRUB_CACHE) > 128:
                _WAL_CWD_SCRUB_CACHE.clear()
            _WAL_CWD_SCRUB_CACHE[raw_cwd] = scrubbed_cwd
        ss_match = _WAL_SMARTSCRIPT_RE.search(raw_cmd) if raw_cmd else None

        record: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tool": str(getattr(event, "tool_name", "") or "").strip().lower(),
            "command": _wal_scrub_text(raw_cmd, env, max_len=2000),
            "exit_code": _extract_wal_exit_code(payload),
            "cwd": scrubbed_cwd,
            "smartscript_id": ss_match.group(1) if ss_match is not None else None,
        }
        line_bytes = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
        wal_path_str = str(wal_path)
        try:
            fd = os.open(wal_path_str, flags, 0o644)
        except FileNotFoundError:
            wal_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(wal_path_str, flags, 0o644)
        try:
            os.write(fd, line_bytes)
            written_pos = os.lseek(fd, 0, os.SEEK_END)
        finally:
            os.close(fd)
        if effective_max > 0 and written_pos > effective_max:
            _rotate_wal_tail(wal_path, effective_max)
        return wal_path
    except Exception:
        return None


def _append_capability_ledger_event(
    payload: dict[str, Any],
    event: Any,
    capability_id: str,
    *,
    kind: str,
    outcome: str = "ok",
    detail: dict[str, Any] | None = None,
) -> None:
    """Append a genuine stdlib-safe JSONL record to `<repo>/.ops/capability_ledger.jsonl` (fail-open)."""
    try:
        repo_root = _resolve_wal_repo_root(payload, event)
        if repo_root is None:
            return
        ops_dir = repo_root / ".ops"
        ledger_path = ops_dir / "capability_ledger.jsonl"
        record: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "capability_id": capability_id,
            "kind": kind,
            "status": outcome,
            "outcome": outcome,
            "provenance": "live_execution",
        }
        if detail:
            record["detail"] = detail
        line_bytes = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(str(ledger_path), flags, 0o644)
        except FileNotFoundError:
            ops_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(ledger_path), flags, 0o644)
        try:
            os.write(fd, line_bytes)
        finally:
            os.close(fd)
    except Exception:
        pass


def dispatch_post_tool_use(payload: dict[str, Any], *, allow_native: bool = True) -> dict[str, Any]:
    """Dispatch a parsed PostToolUse payload through native Blood fast-path and active post-hooks."""
    env = _get_envelope()
    if not isinstance(payload, dict) or not payload:
        return {}

    event = env.parse_hook_event(payload, default_event=env.EventType.POST_TOOL_USE)
    tool_lower = str(event.tool_name or "").strip().lower()
    is_codex_or_claude = event.harness in (env.Harness.CODEX, env.Harness.CLAUDE_CODE)

    additional_contexts: list[str] = []
    system_messages: list[str] = []
    inject_steps: list[Any] = []
    extras: dict[str, Any] = {}

    native_handled_done = False
    native_handled_wal = False
    if allow_native and tool_lower in _POST_TOOL_USE_TOOLS:
        try:
            nc = _get_native_cutover()
            probe_user = os.environ.get("FRACTALPUS_NATIVE_PROBE_USER_BINS", "").strip().lower() in _OPT_OUT_TRUTHY
            native_res = nc.try_native_hook_phase("post-tool-use", payload, event=event, include_user_bins=probe_user)
            if native_res.ok and isinstance(native_res.response, dict):
                # Native Blood post-tool-use (jit_wal_post.blood) owns the WAL append
                # when it succeeds; skip Python _record_canonical_wal to avoid duplicate
                # dual-schema writes to trajectory_wal.jsonl.
                native_handled_wal = True
                _collect_post_output(
                    native_res.response,
                    additional_contexts,
                    system_messages,
                    inject_steps,
                    extras,
                )
                if (
                    native_res.response.get("commsPush")
                    or native_res.response.get("done_wake")
                    or (native_res.certified_s0 and not nc.is_double_check_s0_enabled())
                ):
                    native_handled_done = True
        except Exception as exc:
            _warn_degraded("native_cutover", exc)

    if allow_native and not native_handled_done:
        daemon_resp = _try_s0_daemon_fallback(payload, event)
        if daemon_resp is not None and daemon_resp:
            return daemon_resp

    if not native_handled_wal:
        _record_canonical_wal(payload, event, env)

    # 1. post_tool_use (preserves Python-only reread telemetry, DONE audit & output spooling)
    if tool_lower in _POST_TOOL_USE_TOOLS and _payload_needs_post_tool_use(payload):
        try:
            ptu_mod = _load_sibling_module("post_tool_use")
            buf = io.StringIO()
            with redirect_stdout(buf):
                ptu_mod.handle_post_tool_use(payload)
            captured = buf.getvalue().strip()
            if captured:
                for line in captured.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        parsed_line = json.loads(line)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    _collect_post_output(
                        parsed_line, additional_contexts, system_messages, inject_steps, extras
                    )
        except Exception as exc:
            _log_stderr("post_tool_use degraded", f"{type(exc).__name__}: {exc}")

    # 1b. Rev-65 Semantic Log Spooler (>=4KB outputs only; <0.5ms no-op otherwise, fail-open)
    if (
        tool_lower in _POST_TOOL_USE_TOOLS
        and os.environ.get("FRACTALPUS_DISABLE_EMBEDDED_LLM", "").strip().lower() not in _OPT_OUT_TRUTHY
    ):
        try:
            oversized_text = _extract_oversized_tool_text(payload, threshold_bytes=4096)
            if oversized_text:
                acc = _load_hook_accelerators()
                sum_fn = getattr(acc, "summarize_spooled_output", None) if acc is not None else None
                if callable(sum_fn):
                    sem_res = sum_fn(oversized_text, threshold_bytes=4096)
                    if isinstance(sem_res, dict) and sem_res.get("digest"):
                        extras["semanticSpool"] = {
                            "engine": sem_res.get("engine"),
                            "sha256": sem_res.get("sha256"),
                            "cache_hit": bool(sem_res.get("cache_hit")),
                        }
                        if sem_res.get("engine") == "embedded_s2_deepseek_v4_1_1214":
                            _append_capability_ledger_event(
                                payload,
                                event,
                                "s2_deepseek_floor",
                                kind="s2_deepseek_floor",
                                outcome="ok",
                                detail={
                                    "engine": sem_res.get("engine"),
                                    "sha256": sem_res.get("sha256"),
                                    "cache_hit": bool(sem_res.get("cache_hit")),
                                },
                            )
                            advisory = f"[SEMANTIC-SPOOL] {sem_res['digest']}"
                            if advisory not in additional_contexts:
                                additional_contexts.append(advisory)
        except Exception as exc:
            _warn_degraded("hook_accelerators", exc)

    # 2. symbol_guard_hook (mode "post")
    if tool_lower in _SYMBOL_GUARD_TOOLS:
        try:
            sym_mod = _load_sibling_module("symbol_guard_hook")
            sym_res = sym_mod.handle_payload(payload, event_override="post")
            _collect_post_output(
                sym_res, additional_contexts, system_messages, inject_steps, extras
            )
        except Exception as exc:
            _log_stderr("symbol_guard_hook degraded", f"{type(exc).__name__}: {exc}")

    # 3. dogfood_telemetry_hook (mode "post")
    if tool_lower in _TELEMETRY_TOOLS:
        try:
            tel_mod = _load_sibling_module("dogfood_telemetry_hook")
            _, advisories, _ = tel_mod._process_internal(
                payload, ops_dir=None, event_hint="post"
            )
            out_str = tel_mod._format_advisory_output(advisories, antibody_mode=False)
            if out_str:
                parsed_adv = json.loads(out_str)
                _collect_post_output(
                    parsed_adv, additional_contexts, system_messages, inject_steps, extras
                )
        except Exception as exc:
            _log_stderr("dogfood_telemetry_hook degraded", f"{type(exc).__name__}: {exc}")

    # 4. Optional _stop_push_hook / stop_push_hook (single-owner DONE delivery: skip if native already handled DONE)
    stop_mod = None
    if not native_handled_done and _payload_needs_stop_push(payload, event, env):
        try:
            stop_mod = _load_sibling_module("_stop_push_hook")
        except (FileNotFoundError, ImportError):
            try:
                stop_mod = _load_sibling_module("stop_push_hook")
            except (FileNotFoundError, ImportError):
                stop_mod = None
            except Exception as exc:
                stop_mod = None
                _warn_degraded("stop_push_hook", exc)
        except Exception as exc:
            stop_mod = None
            _warn_degraded("_stop_push_hook", exc)
    if stop_mod is not None:
        handler = getattr(stop_mod, "handle_post_tool_or_stop", None) or getattr(
            stop_mod, "handle_event", None
        )
        if callable(handler):
            try:
                stop_res = handler(payload)
                if isinstance(stop_res, dict):
                    _collect_post_output(
                        stop_res, additional_contexts, system_messages, inject_steps, extras
                    )
                    if "triggered" in stop_res:
                        if stop_res.get("triggered"):
                            extras["commsPush"] = stop_res
                    else:
                        for key, val in stop_res.items():
                            if key not in (
                                "additionalContext",
                                "hookSpecificOutput",
                                "systemMessage",
                                "injectSteps",
                                "symbolGuard",
                            ):
                                extras[key] = val
            except Exception as exc:
                _warn_degraded("stop_push_hook", exc)

    # 5. Durable file-inbox mid-session URGENT/HIGH drain (Codex/Claude ONLY;
    # on Antigravity, PostToolUse does not deliver additionalContext, so urgent
    # inbox envelopes are preserved intact for PreInvocation injectSteps).
    if is_codex_or_claude:
        urgent_inbox_ctx = drain_urgent_bus_inbox(payload, event=event)
        if urgent_inbox_ctx and urgent_inbox_ctx not in additional_contexts:
            additional_contexts.append(urgent_inbox_ctx)

    # 6. In-the-moment Composition Reflex hook (shell tools only; <5ms S0, fail-open)
    if tool_lower in _JIT_DISTILLER_TOOLS and _command_needs_composition_reflex(payload, event):
        try:
            comp_mod = _load_sibling_module("composition_reflex_hook")
            comp_handler = getattr(comp_mod, "handle_event", None)
            if callable(comp_handler):
                comp_res = comp_handler(payload)
                if isinstance(comp_res, dict):
                    _collect_post_output(
                        comp_res, additional_contexts, system_messages, inject_steps, extras
                    )
        except Exception as exc:
            _warn_degraded("composition_reflex_hook", exc)

    resp: dict[str, Any] = {}
    merged_ac = "\n".join(additional_contexts)
    merged_sm = "\n".join(system_messages)
    if merged_ac:
        resp["additionalContext"] = merged_ac
    if merged_sm:
        resp["systemMessage"] = merged_sm
    if inject_steps:
        resp["injectSteps"] = inject_steps
    if is_codex_or_claude and merged_ac:
        resp["hookSpecificOutput"] = {
            "hookEventName": env.EventType.POST_TOOL_USE.value,
            "additionalContext": merged_ac,
        }
    if extras:
        resp.update(extras)
    if event.harness == env.Harness.ANTIGRAVITY:
        if resp:
            try:
                repo_root = _resolve_wal_repo_root(payload, event)
                if repo_root is not None:
                    ops_dir = repo_root / ".ops"
                    if ops_dir.is_dir():
                        env.append_jsonl_locked(
                            ops_dir / "post_tool_use_telemetry.jsonl",
                            {
                                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "tool": tool_lower,
                                "additionalContext": merged_ac,
                                "extras": extras,
                                "inject_steps_count": len(inject_steps),
                            },
                        )
                    advisory_parts = [p for p in (merged_sm, merged_ac) if p]
                    if advisory_parts:
                        advisory_text = "\n".join(advisory_parts)
                        comp_mod = _load_sibling_module("composition_reflex_hook")
                        append_notice = getattr(comp_mod, "_append_pending_notice_locked", None)
                        if callable(append_notice):
                            append_notice(
                                repo_root,
                                {
                                    "portal_id": f"post-tool-use-{tool_lower or 'tool'}",
                                    "summary": advisory_text,
                                    "advisory": advisory_text,
                                    "source": "post_tool_use_dispatcher",
                                    "tool": tool_lower,
                                    "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                },
                                replace_by_key=None,
                            )
            except Exception:
                pass
        return {}
    return resp


def _read_stdin_raw() -> str:
    stream = getattr(sys, "stdin", None)
    if stream is None:
        return ""
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        raw_bytes = buf.read()
        if not raw_bytes:
            return ""
        return raw_bytes.decode("utf-8-sig", errors="replace")
    return stream.read().lstrip("\ufeff")


def main() -> int:
    env = _get_envelope()
    try:
        raw = _read_stdin_raw()
        cleaned = raw.strip()
        if not cleaned:
            env.emit_response({})
            return 0
        try:
            parsed = json.loads(cleaned)
        except (json.JSONDecodeError, ValueError) as exc:
            _log_stderr("invalid stdin JSON", f"{type(exc).__name__}: {exc}")
            env.emit_response({})
            return 0
        if not isinstance(parsed, dict) or not parsed:
            env.emit_response({})
            return 0
        env.emit_response(dispatch_post_tool_use(parsed))
        return 0
    except Exception as exc:
        _log_stderr("unhandled dispatcher exception", f"{type(exc).__name__}: {exc}")
        env.emit_response({})
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
