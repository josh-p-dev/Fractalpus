"""Single-process PreToolUse hook dispatcher.

Pure Python 3.10+ stdlib only, zero PYTHONPATH required, LF line endings.
Reads stdin once and runs active PreToolUse hooks in deterministic order:
  1. guard_universal_safety (fail-closed, short-circuit on deny)
  1.25. anti_crawler_guard (anti-crawler / anti-bot shell gate, short-circuit on deny)
  2. shift_staleness_guard (RED-zone rotation hard gate, short-circuit on deny)
  3. fractal_topology_guard (fail-closed, short-circuit on deny)
  4. symbol_guard_hook --event pre (advisory, short-circuit if deny)
  5. dogfood_telemetry_hook --event pre (non-blocking telemetry + antibody advisory)
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import hmac
import importlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import types
from typing import Any

_HOOKS_DIR = Path(__file__).resolve().parent
_CELLS_DIR = _HOOKS_DIR / "pre_tool_use_cells"
_MODULE_CACHE: dict[str, Any] = {}
_CELL_MODULE_CACHE: dict[str, Any] = {}
_NATIVE_SHA256_CACHE: dict[tuple[str, int, int], str] = {}

_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA256SUM_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_NATIVE_HASH_CHUNK_SIZE: int = 65536
_NATIVE_HANDOFF_TIMEOUT_S: float = 2.0
_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
_DEFAULT_WALL_TIMEOUT_S: float = 15.0
_DEFAULT_MAX_RSS_MB: int = 1024
_PROCESS_JOB_HANDLE: Any = None

_URGENT_PRIORITIES: frozenset[str] = frozenset({"urgent", "high"})
_URGENT_KINDS: frozenset[str] = frozenset({
    "BLOCKED",
    "HEARTBEAT_ALERT",
    "HANDOFF",
    "CONTRACT_CHANGE",
    "GLOB_REQUEST",
})
_LEGACY_URGENT_SUBJECT_TOKENS: tuple[str, ...] = ("urgent", "heartbeat", "escalat", "blocked")
_INBOX_CONTEXT_MAX_CHARS: int = 2500
_INBOX_MARKER: str = "[COMMS-V2-INBOX]"
_CURSOR_SCHEMA_VERSION: str = "1.0"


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


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError, OSError):
                pass


def _log_stderr(prefix: str, detail: str) -> None:
    try:
        if hasattr(sys.stderr, "reconfigure"):
            try:
                sys.stderr.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError, OSError):
                pass
        sys.stderr.write(f"[pre_tool_use_dispatcher] {prefix}: {_redact_single_line(detail)}\n")
        sys.stderr.flush()
    except Exception:
        pass


_SAFETY_TOOLS: frozenset[str] = frozenset({
    "run_command",
    "read_file",
    "view_file",
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    # Codex / external equivalents
    "bash",
    "read",
    "edit",
    "write",
    "multiedit",
    "apply_patch",
    "execute_command",
    "powershell",
    "pwsh",
    "shell",
    "cmd",
})

_ANTI_CRAWLER_TOOLS: frozenset[str] = frozenset({
    "run_command",
    "bash",
    "shell",
    "powershell",
    "pwsh",
    "cmd",
    "execute_command",
})

_TOPOLOGY_TOOLS: frozenset[str] = frozenset({
    "schedule",
    "send_message",
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "swarm",
    "run_command",
    "invoke_subagent",
    # Codex / external equivalents
    "bash",
    "edit",
    "write",
    "multiedit",
    "apply_patch",
    "execute_command",
    "powershell",
    "pwsh",
    "shell",
    "cmd",
    "agent",
    "task",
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
    "run_command",
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    # Codex / external equivalents
    "bash",
    "edit",
    "write",
    "multiedit",
    "apply_patch",
    "execute_command",
    "powershell",
    "pwsh",
    "shell",
    "cmd",
})


_COMPOSITION_REFLEX_TOOLS: frozenset[str] = frozenset({
    "run_command",
    "bash",
    "shell",
    "powershell",
    "pwsh",
    "cmd",
    "execute_command",
    "exec_command",
    "terminal",
})

_ANTIGRAVITY_PRE_TOOL_USE_ALLOWED_KEYS: frozenset[str] = frozenset({
    "decision",
    "reason",
    "permissionOverrides",
    "overwrite",
})


def _sanitize_pre_tool_use_response(resp: Any, harness: Any) -> dict[str, Any]:
    """Enforce strict Antigravity protojson PreToolUseHookResult keys for non-Codex/Claude harnesses."""
    if not isinstance(resp, dict) or not resp:
        return {}
    env = _get_envelope()
    if harness in (env.Harness.CODEX, env.Harness.CLAUDE_CODE):
        return resp
    sanitized: dict[str, Any] = {
        k: v for k, v in resp.items() if k in _ANTIGRAVITY_PRE_TOOL_USE_ALLOWED_KEYS
    }
    if _is_deny_response(resp):
        sanitized["decision"] = "deny"
        if not str(sanitized.get("reason") or "").strip():
            hso = resp.get("hookSpecificOutput")
            fallback_reason = ""
            if isinstance(hso, dict):
                fallback_reason = str(
                    hso.get("permissionDecisionReason")
                    or hso.get("reason")
                    or hso.get("additionalContext")
                    or ""
                ).strip()
            if not fallback_reason:
                fallback_reason = str(
                    resp.get("systemMessage") or resp.get("additionalContext") or ""
                ).strip()
            if fallback_reason:
                sanitized["reason"] = fallback_reason
    return sanitized


def _is_deny_response(resp: Any) -> bool:
    if not isinstance(resp, dict):
        return False
    if str(resp.get("decision") or "").strip().lower() in {"deny", "block"}:
        return True
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        if str(hso.get("permissionDecision") or "").strip().lower() in {"deny", "block"}:
            return True
        if str(hso.get("decision") or "").strip().lower() in {"deny", "block"}:
            return True
    return False


def _collect_advisories(
    resp: Any,
    additional_contexts: list[str],
    system_messages: list[str],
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
    if "symbolGuard" in resp and isinstance(resp["symbolGuard"], dict):
        extras["symbolGuard"] = resp["symbolGuard"]


def _is_truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY_ENV_VALUES


def _validate_sha256_hex(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not _SHA256_HEX_RE.match(cleaned):
        return None
    return cleaned.lower()


def _extract_workspace_candidates(payload: dict[str, Any] | None, event: Any | None = None) -> list[str]:
    candidates: list[str] = []
    if isinstance(payload, dict):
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
    if event is not None:
        ev_cwd = getattr(event, "cwd", "")
        if isinstance(ev_cwd, str) and ev_cwd.strip():
            candidates.append(ev_cwd.strip())
        for item in getattr(event, "workspace_paths", ()) or ():
            if isinstance(item, str) and item.strip():
                candidates.append(item.strip())
    deduped: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        if raw not in seen:
            seen.add(raw)
            deduped.append(raw)
    return deduped


def _lookup_expected_sha256_from_sums(bin_path: Path) -> str | None:
    target_name = bin_path.name
    for filename in ("SHA256SUMS.txt", "fractalpus-native-SHA256SUMS.txt"):
        sums_path = bin_path.parent / filename
        try:
            if not sums_path.is_file():
                continue
            text = sums_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            match = _SHA256SUM_LINE_RE.match(stripped)
            if not match:
                continue
            digest_hex = match.group(1).lower()
            raw_entry = match.group(2).strip()
            entry_base = Path(raw_entry.replace("\\", "/")).name
            if raw_entry == target_name or entry_base == target_name:
                return digest_hex
    return None


def _lookup_expected_sha256_from_manifest(bin_path: Path) -> str | None:
    manifest_path = bin_path.parent / "native_manifest.json"
    try:
        if not manifest_path.is_file():
            return None
        data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    direct = _validate_sha256_hex(data.get("sha256"))
    if direct is not None:
        return direct
    binaries = data.get("binaries")
    if isinstance(binaries, dict):
        entry = binaries.get(bin_path.name)
        if isinstance(entry, dict):
            return _validate_sha256_hex(entry.get("sha256"))
        return _validate_sha256_hex(entry)
    return None


def _lookup_expected_sha256(bin_path: Path, *, allow_env: bool) -> str | None:
    if allow_env:
        env_sha = os.environ.get("FRACTALPUS_NATIVE_HOOK_SHA256", "").strip()
        if env_sha:
            valid = _validate_sha256_hex(env_sha)
            if valid is None:
                _log_stderr("native hook rejected", "malformed FRACTALPUS_NATIVE_HOOK_SHA256 (must be 64-hex)")
            return valid
    from_sums = _lookup_expected_sha256_from_sums(bin_path)
    if from_sums is not None:
        return from_sums
    return _lookup_expected_sha256_from_manifest(bin_path)


def _compute_cached_sha256(resolved_path: Path) -> str:
    st = resolved_path.stat()
    cache_key = (str(resolved_path), st.st_mtime_ns, st.st_size)
    cached = _NATIVE_SHA256_CACHE.get(cache_key)
    if cached is not None:
        return cached
    hasher = hashlib.sha256()
    with open(resolved_path, "rb") as fh:
        while True:
            chunk = fh.read(_NATIVE_HASH_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    digest = hasher.hexdigest().lower()
    if len(_NATIVE_SHA256_CACHE) > 64:
        _NATIVE_SHA256_CACHE.clear()
    _NATIVE_SHA256_CACHE[cache_key] = digest
    return digest


def _verify_native_candidate(bin_path: Path, *, allow_env: bool) -> Path | None:
    try:
        resolved = bin_path.resolve()
    except OSError as exc:
        _log_stderr("native hook path error", f"{type(exc).__name__}: {exc}")
        return None
    expected_sha256 = _lookup_expected_sha256(bin_path, allow_env=allow_env)
    if expected_sha256 is None and bin_path != resolved:
        expected_sha256 = _lookup_expected_sha256(resolved, allow_env=False)
    if expected_sha256 is None:
        _log_stderr("native hook rejected", f"missing or invalid expected SHA-256 for {resolved.name}")
        return None
    try:
        actual_sha256 = _compute_cached_sha256(resolved)
    except OSError as exc:
        _log_stderr("native hook hash error", f"{type(exc).__name__}: {exc}")
        return None
    if not hmac.compare_digest(actual_sha256, expected_sha256):
        _log_stderr("native hook rejected", f"SHA-256 mismatch for {resolved.name}")
        return None
    return resolved


def _auto_probe_candidates(ws_root: Path) -> list[Path]:
    is_win = os.name == "nt"
    suffixes = (".exe", "") if is_win else ("", ".exe")
    rel_bases = (
        (".ops", "native", "fractalpus-native"),
        ("fractalpus-native", "hooks", "target", "release", "fractalpus-native-hooks"),
        ("fractalpus-native", "target", "release", "fractalpus-native"),
    )
    out: list[Path] = []
    for parts in rel_bases:
        for suf in suffixes:
            out.append(ws_root.joinpath(*parts[:-1], parts[-1] + suf))
    return out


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
    enabled = _is_truthy_env("FRACTALPUS_USE_HOOK_DAEMON")
    if not enabled:
        for raw in _extract_workspace_candidates(payload, event=event):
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
        res = cutover.dispatch_pre_tool_use(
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
        _log_stderr("hooks_s0_cutover daemon fallback degraded", f"{type(exc).__name__}: {exc}")
    return None


def resolve_verified_native_hook_binary(
    payload: dict[str, Any] | None = None,
    event: Any | None = None,
) -> Path | None:
    """Resolve and SHA-256-verify the optional `fractalpus-native` hook binary."""
    return _get_native_cutover().resolve_verified_native_hook_binary(
        payload,
        event=event,
        include_user_bins=_is_truthy_env("FRACTALPUS_NATIVE_PROBE_USER_BINS"),
    )


def _response_has_inbox_marker(resp: dict[str, Any]) -> bool:
    ac = resp.get("additionalContext")
    if isinstance(ac, str) and _INBOX_MARKER in ac:
        return True
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        hac = hso.get("additionalContext")
        if isinstance(hac, str) and _INBOX_MARKER in hac:
            return True
    return False


def _merge_inbox_context_into_response(
    resp: dict[str, Any],
    inbox_ctx: str,
    event: Any | None = None,
) -> dict[str, Any]:
    existing_ac = resp.get("additionalContext")
    if isinstance(existing_ac, str) and existing_ac.strip():
        merged_ac = existing_ac.rstrip() + "\n" + inbox_ctx
    else:
        merged_ac = inbox_ctx
    resp["additionalContext"] = merged_ac

    env = _get_envelope()
    harness = getattr(event, "harness", None) if event is not None else None
    is_codex_or_claude = harness in (env.Harness.CODEX, env.Harness.CLAUDE_CODE)
    existing_hso = resp.get("hookSpecificOutput")
    if is_codex_or_claude or isinstance(existing_hso, dict):
        hso = dict(existing_hso) if isinstance(existing_hso, dict) else {}
        if "hookEventName" not in hso:
            hso["hookEventName"] = env.EventType.PRE_TOOL_USE.value
        existing_hac = hso.get("additionalContext")
        if isinstance(existing_hac, str) and existing_hac.strip():
            hso["additionalContext"] = existing_hac.rstrip() + "\n" + inbox_ctx
        else:
            hso["additionalContext"] = merged_ac
        resp["hookSpecificOutput"] = hso
    return resp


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
    for raw in _extract_workspace_candidates(payload, event=event):
        base = Path(raw)
        direct = base / ".ops" / "bus_inbox"
        if direct.is_dir():
            return direct
        cur = base
        for _ in range(4):
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
            up = cur / ".ops" / "bus_inbox"
            if up.is_dir():
                return up
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        fallback = Path(env_ops).expanduser() / "bus_inbox"
        if fallback.is_dir():
            return fallback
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
    if not prio:
        kind = str(data.get("kind") or "").strip().upper()
        if kind in _URGENT_KINDS:
            return True
        subj = str(data.get("subject") or "").strip().lower()
        if subj and any(tok in subj for tok in _LEGACY_URGENT_SUBJECT_TOKENS):
            return True
    return False


def _extract_record_idem(record: dict[str, Any]) -> str:
    env_obj = record.get("envelope") if isinstance(record.get("envelope"), dict) else {}
    for val in (
        record.get("idempotency_key"),
        env_obj.get("idempotency_key"),
        record.get("envelope_id"),
        env_obj.get("envelope_id"),
        record.get("id"),
        env_obj.get("id"),
    ):
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_record_seq(record: dict[str, Any]) -> int | None:
    env_obj = record.get("envelope") if isinstance(record.get("envelope"), dict) else {}
    for val in (record.get("seq"), env_obj.get("seq")):
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return None


def _default_cursor(recipient_key: str) -> dict[str, Any]:
    return {
        "schema_version": _CURSOR_SCHEMA_VERSION,
        "recipient_key": recipient_key,
        "last_seq": 0,
        "last_acked_seq": 0,
        "acked_idempotency_keys": [],
        "updated_at_utc": "",
    }


def _load_cursor(cursor_path: Path, recipient_key: str, env: Any) -> dict[str, Any]:
    raw = env.read_json_file(cursor_path, default=None)
    cursor = _default_cursor(recipient_key)
    if not isinstance(raw, dict):
        return cursor
    if isinstance(raw.get("recipient_key"), str) and raw["recipient_key"].strip():
        cursor["recipient_key"] = raw["recipient_key"].strip()
    last_seq = raw.get("last_seq")
    if isinstance(last_seq, int) and not isinstance(last_seq, bool) and last_seq >= 0:
        cursor["last_seq"] = last_seq
    last_acked = raw.get("last_acked_seq")
    if isinstance(last_acked, int) and not isinstance(last_acked, bool) and last_acked >= 0:
        cursor["last_acked_seq"] = last_acked
    if cursor["last_seq"] < cursor["last_acked_seq"]:
        cursor["last_seq"] = cursor["last_acked_seq"]
    raw_keys = raw.get("acked_idempotency_keys")
    if isinstance(raw_keys, list):
        deduped: list[str] = []
        seen: set[str] = set()
        for item in raw_keys:
            if isinstance(item, str) and item.strip() and item.strip() not in seen:
                key = item.strip()
                seen.add(key)
                deduped.append(key)
        cursor["acked_idempotency_keys"] = deduped
    updated = raw.get("updated_at_utc")
    if isinstance(updated, str):
        cursor["updated_at_utc"] = updated
    return cursor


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


def _harness_preserves_tool_context(harness: Any, env: Any) -> bool:
    """Return True only for harnesses whose PreToolUse protocol preserves additionalContext.

    On Antigravity, strict protojson PreToolUseHookResult strips additionalContext;
    urgent inbox envelopes MUST stay untouched until PreInvocation injects them via
    `injectSteps`.
    """
    return harness in (env.Harness.CODEX, env.Harness.CLAUDE_CODE)


def drain_urgent_bus_inbox(
    payload: dict[str, Any],
    event: Any | None = None,
    *,
    surfaced_by: str = "pre_tool_use_dispatcher",
) -> str:
    """Fast-path (<5ms no-op) mid-session drainer for URGENT/HIGH bus inbox envelopes.

    Drains ONLY URGENT/HIGH records (or empty-priority records with urgent kind) from
    `.ops/bus_inbox/<safe_cid>.jsonl` and legacy `<safe_cid>_*.json` files, preserving
    NORMAL/DIGEST records completely untouched on disk. Synchronizes acks and seqs into
    the shared `<safe_cid>.cursor.json` under `.<safe_cid>.jsonl.lock`. Fail-open on errors.
    """
    try:
        env = _get_envelope()
        if event is None:
            event = env.parse_hook_event(payload, default_event=env.EventType.PRE_TOOL_USE)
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

        lock_path = inbox_dir / f".{safe_id}.jsonl.lock"
        cursor_path = inbox_dir / f"{safe_id}.cursor.json"
        rendered_entries: list[str] = []
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        with env.file_lock(lock_path, timeout_s=0.5):
            cursor = _load_cursor(cursor_path, conv_id, env)
            acked_keys: list[str] = list(cursor["acked_idempotency_keys"])
            acked_set: set[str] = set(acked_keys)
            max_drained_seq = int(cursor["last_acked_seq"])
            cursor_dirty = False

            # 1. Comms v2 JSONL spool: drain ONLY URGENT/HIGH, preserve NORMAL/DIGEST.
            if has_jsonl:
                try:
                    raw_text = jsonl_path.read_text(encoding="utf-8-sig")
                except OSError:
                    raw_text = ""
                if raw_text:
                    urgent_recs: list[dict[str, Any]] = []
                    remaining_lines: list[str] = []
                    jsonl_changed = False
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
                            jsonl_changed = True
                            idem = _extract_record_idem(obj)
                            if idem and idem in acked_set:
                                continue
                            if idem:
                                acked_set.add(idem)
                                acked_keys.append(idem)
                                cursor_dirty = True
                            seq_val = _extract_record_seq(obj)
                            if seq_val is not None and seq_val > max_drained_seq:
                                max_drained_seq = seq_val
                                cursor_dirty = True
                            urgent_recs.append(obj)
                        else:
                            remaining_lines.append(line)
                    if jsonl_changed:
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
                for msg_path in legacy_files:
                    data = env.read_json_file(msg_path, default=None)
                    if not isinstance(data, dict) or not _is_urgent_legacy_message(data):
                        continue
                    idem = _extract_record_idem(data)
                    already_acked = bool(idem and idem in acked_set)
                    data["status"] = "delivered"
                    data["delivered_utc"] = now_utc
                    data["delivery_attempts"] = int(data.get("delivery_attempts") or 0) + 1
                    data["last_surfaced_utc"] = now_utc
                    data["last_surfaced_by"] = surfaced_by
                    try:
                        env.atomic_write_json(msg_path, data)
                    except OSError:
                        continue
                    if already_acked:
                        continue
                    if idem:
                        acked_set.add(idem)
                        acked_keys.append(idem)
                        cursor_dirty = True
                    seq_val = _extract_record_seq(data)
                    if seq_val is not None and seq_val > max_drained_seq:
                        max_drained_seq = seq_val
                        cursor_dirty = True
                    sender = str(data.get("from") or data.get("sender") or "bus").strip()
                    subj = str(data.get("subject") or data.get("kind") or msg_path.name).strip()
                    body = str(data.get("body") or data.get("message") or "").strip()
                    entry_line = f"- [{sender}] {subj}: {body}" if body else f"- [{sender}] {subj}"
                    rendered_entries.append(entry_line)

            if cursor_dirty:
                cursor["schema_version"] = _CURSOR_SCHEMA_VERSION
                cursor["last_acked_seq"] = max(int(cursor["last_acked_seq"]), max_drained_seq)
                cursor["last_seq"] = max(int(cursor["last_seq"]), cursor["last_acked_seq"])
                cursor["acked_idempotency_keys"] = acked_keys
                cursor["updated_at_utc"] = now_utc
                env.atomic_write_json(cursor_path, cursor)

        if not rendered_entries:
            return ""

        prefix = f"{_INBOX_MARKER}\n"
        body_text = "\n".join(rendered_entries)
        redacted_body = str(
            env.redact_secret_text(body_text, max_len=max(64, _INBOX_CONTEXT_MAX_CHARS - len(prefix)))
        )
        return prefix + redacted_body
    except Exception as exc:
        _log_stderr("urgent_bus_inbox degraded", f"{type(exc).__name__}: {exc}")
        return ""


_STANDALONE_HOOKS_STEMS: frozenset[str] = frozenset({
    "fractalpus-hooks",
    "fractalpus-native-hooks",
})
_NATIVE_CAPABILITY_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}


def _is_unified_native_binary(bin_path: Path) -> bool:
    """Return True for unified `fractalpus-native` binaries (`hooks pre-tool-use`)."""
    return bool(_get_native_cutover().is_unified_native_binary(bin_path))


def _build_native_pre_tool_use_cmd(bin_path: Path) -> list[str]:
    """Build argv for unified `fractalpus-native` (`hooks pre-tool-use`) vs standalone/legacy binary."""
    return list(_get_native_cutover().build_native_hook_cmd(bin_path, "pre-tool-use"))


def check_native_hook_binary_capabilities(bin_path: Path) -> dict[str, Any]:
    """Probe a verified native binary for unified `hooks` subcommand support (cached by mtime+size)."""
    return dict(_get_native_cutover().check_native_hook_binary_capabilities(bin_path))


def _build_native_pre_tool_use_argv(bin_path: Path) -> list[str]:
    """Return the exact CLI argv to invoke PreToolUse on a verified native binary."""
    return _build_native_pre_tool_use_cmd(bin_path)


_VERIFIED_NATIVE_RESP_IDS: set[int] = set()


def try_native_pre_tool_use_handoff(
    payload: dict[str, Any],
    event: Any | None = None,
    *,
    raw_json: bytes | None = None,
    drain_inbox: bool = True,
) -> dict[str, Any] | None:
    """Attempt dual-mode handoff to verified `fractalpus-native hooks pre-tool-use` (or standalone/legacy) binary."""
    if drain_inbox:
        # Direct callers own the drain. The dispatcher checks before handing off.
        safety_deny = _run_universal_safety_guard(payload, event)
        if safety_deny is not None:
            return safety_deny
    nc = _get_native_cutover()
    res = nc.try_native_hook_phase(
        "pre-tool-use",
        payload,
        event=event,
        raw_json=raw_json,
        include_user_bins=_is_truthy_env("FRACTALPUS_NATIVE_PROBE_USER_BINS"),
    )
    if not res.ok or not isinstance(res.response, dict):
        return None
    native_resp = res.response
    if res.certified_s0 and not drain_inbox:
        if len(_VERIFIED_NATIVE_RESP_IDS) > 128:
            _VERIFIED_NATIVE_RESP_IDS.clear()
        _VERIFIED_NATIVE_RESP_IDS.add(id(native_resp))

    if _is_deny_response(native_resp):
        return native_resp

    env = _get_envelope()
    eff_event = event if event is not None else env.parse_hook_event(payload, default_event=env.EventType.PRE_TOOL_USE)
    if (
        drain_inbox
        and _harness_preserves_tool_context(eff_event.harness, env)
        and not _response_has_inbox_marker(native_resp)
    ):
        urgent_inbox_ctx = drain_urgent_bus_inbox(payload, event=eff_event)
        if urgent_inbox_ctx:
            _merge_inbox_context_into_response(native_resp, urgent_inbox_ctx, event=eff_event)
    return native_resp


def _load_guard_cell(name: str) -> Any:
    """Lazy-load a single cell from `hooks/guards/` without importing all guards or mutating `sys.path`."""
    cache_key = f"guards.{name}"
    cached = _MODULE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    _ensure_hooks_package()
    guards_dir = _HOOKS_DIR / "guards"
    pkg_init = guards_dir / "__init__.py"
    guards_pkg_key = "hooks.guards"
    existing_pkg = sys.modules.get(guards_pkg_key)
    pkg_matches = False
    if existing_pkg is not None and getattr(existing_pkg, "__file__", None):
        try:
            pkg_matches = Path(existing_pkg.__file__).resolve() == pkg_init.resolve()
        except OSError:
            pkg_matches = False
    if not pkg_matches:
        pkg_spec = importlib.util.spec_from_file_location(
            guards_pkg_key,
            str(pkg_init),
            submodule_search_locations=[str(guards_dir)],
        )
        if pkg_spec is None or pkg_spec.loader is None:
            raise ImportError(f"Cannot load hooks.guards package from {pkg_init}")
        guards_pkg = importlib.util.module_from_spec(pkg_spec)
        sys.modules[guards_pkg_key] = guards_pkg
        setattr(sys.modules["hooks"], "guards", guards_pkg)
        try:
            pkg_spec.loader.exec_module(guards_pkg)
        except Exception:
            sys.modules.pop(guards_pkg_key, None)
            raise
    full_name = f"{guards_pkg_key}.{name}"
    cell_path = guards_dir / f"{name}.py"
    existing = sys.modules.get(full_name)
    if existing is not None and getattr(existing, "__file__", None):
        try:
            if Path(existing.__file__).resolve() == cell_path.resolve():
                _MODULE_CACHE[cache_key] = existing
                return existing
        except OSError:
            pass
    module = importlib.import_module(full_name)
    _MODULE_CACHE[cache_key] = module
    return module


def _patch_scan_parts(patch: str) -> tuple[str, str]:
    """Separate intact path headers from additions, ignoring removals and context."""
    headers, additions = [], []
    lines = patch.splitlines()
    in_hunk = False
    for i, line in enumerate(lines):
        if line.startswith("@@"):
            in_hunk = True
            continue
        # Plain unified diffs can start another file without a diff --git marker.
        if line.startswith(("*** ", "diff --git ")) or (
            line.startswith(("--- ", "---\t")) and i + 2 < len(lines)
            and lines[i + 1].startswith(("+++ ", "+++\t")) and lines[i + 2].startswith("@@")
        ):
            in_hunk = False
            headers.append(line)
        elif not in_hunk and line.startswith(("--- ", "---\t", "+++ ", "+++\t")):
            headers.append(line)
        elif line.startswith("+"):
            additions.append(line)
    return "\n".join(headers), "\n".join(additions)


def _patch_guard_view(data: dict[str, Any]) -> dict[str, Any]:
    """Keep patch targets and additions for the topology guard's second scan."""
    view = data.copy()
    for key, value in data.items():
        if key.lower() not in {
            "toolcall", "tool_input", "toolinput", "args", "arguments", "parameters",
            "patch", "input", "content", "text", "diff", "diff_text", "difftext",
        }:
            continue
        if isinstance(value, dict):
            view[key] = _patch_guard_view(value)
        elif isinstance(value, str):
            view[key] = "\n".join(_patch_scan_parts(value))
    return view


def _run_bucket_a_secret_scan(
    event: Any,
    env: Any,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Run pure-stdlib Bucket-A secret/path scan from `octopus_quality_reflex_guard` (fail-closed)."""
    try:
        qmod = _load_guard_cell("octopus_quality_reflex_guard")
        tool_args = event.tool_input if isinstance(getattr(event, "tool_input", None), dict) else {}
        is_patch = event.tool_name.lower() == "apply_patch"
        # Patch aliases must not also be scanned as whole-file writes.
        scan_args = tool_args
        if is_patch:
            scan_args = {k: v for k, v in tool_args.items() if k.lower() not in ("content", "text")}
        changed_files, file_contents, diff_text = qmod._extract_targets_and_contents(
            payload if isinstance(payload, dict) else {},
            scan_args,
        )
        if is_patch:
            additions = []
            for patch in (diff_text, *qmod._extract_patch_texts(tool_args)):
                headers, added = _patch_scan_parts(patch)
                changed_files.extend(qmod._extract_target_paths("apply_patch", {"patch": headers}))
                additions.append(added)
            diff_text = "\n".join(additions)
        command = qmod._extract_command_text(tool_args)
        rule = qmod._scan_bucket_a(changed_files, file_contents, diff_text, command)
        if rule:
            return env.format_hook_response(
                decision="deny",
                reason=f"[PRE-TOOL-USE DISPATCHER] [{rule}] Blocked by Bucket-A safety scanner.",
                harness=event.harness,
                event_type=env.EventType.PRE_TOOL_USE,
            )
    except Exception as exc:
        detail = _redact_single_line(f"{type(exc).__name__}: {exc}")
        _log_stderr("bucket_a secret scan failed (fail-closed)", detail)
        return env.format_hook_response(
            decision="deny",
            reason=f"[PRE-TOOL-USE DISPATCHER] FAIL-CLOSED: Bucket-A safety scan error ({detail}).",
            harness=event.harness,
            event_type=env.EventType.PRE_TOOL_USE,
        )
    return None


def _run_universal_safety_guard(
    payload: dict[str, Any],
    event: Any | None = None,
) -> dict[str, Any] | None:
    """Run Bucket-A pure-stdlib `guard_universal_safety` + secret scan (fail-closed on deny or error)."""
    env = _get_envelope()
    if event is None:
        event = env.parse_hook_event(payload, default_event=env.EventType.PRE_TOOL_USE)
    tool_lower = str(event.tool_name or payload.get("toolName") or "").strip().lower()
    if tool_lower in {"exec_command", "terminal"}:
        tool_lower = "run_command"
    if tool_lower not in _SAFETY_TOOLS and tool_lower != "":
        return None
    try:
        safety_mod = _load_sibling_module("guard_universal_safety")
        # The envelope only keeps dict inputs. Preserve raw commands and patches
        # for both stdlib checks without changing the payload sent to native.
        qmod = _load_guard_cell("octopus_quality_reflex_guard")
        args = event.tool_input or qmod._extract_tool_args(payload)
        call = payload.get("toolCall")
        raw = call.get("args") if isinstance(call, dict) else None
        if not isinstance(raw, str):
            raw = qmod._get_first_str(payload, ("tool_input", "toolInput", "input", "args", "arguments"))
        if tool_lower == "apply_patch" and not args:
            args = {"patch": raw or payload.get("patch")}
        if tool_lower in safety_mod._SHELL_TOOL_NAMES:
            command = (
                qmod._extract_command_text(args) or args.get("commandLine")
                or qmod._extract_command_text(payload) or payload.get("commandLine") or raw
            )
            if command:
                args = {**args, "CommandLine": command}
        event = replace(event, tool_name=tool_lower, tool_input=args)
        safety_res = safety_mod._evaluate_hook_event(event)
        if isinstance(safety_res, dict) and str(safety_res.get("decision") or "").lower() in {"deny", "block"}:
            return env.format_hook_response(
                decision="deny",
                reason=str(safety_res.get("reason") or "Blocked by universal safety guard."),
                harness=event.harness,
                event_type=env.EventType.PRE_TOOL_USE,
            )
    except Exception as exc:
        detail = _redact_single_line(f"{type(exc).__name__}: {exc}")
        _log_stderr("guard_universal_safety failed (fail-closed)", detail)
        return env.format_hook_response(
            decision="deny",
            reason=f"[PRE-TOOL-USE DISPATCHER] FAIL-CLOSED: guard_universal_safety error ({detail}).",
            harness=event.harness,
            event_type=env.EventType.PRE_TOOL_USE,
        )
    return _run_bucket_a_secret_scan(event, env, payload=payload)


def _run_plan_contract_gate(
    payload: dict[str, Any],
    event: Any | None = None,
) -> dict[str, Any] | None:
    """Run pure-stdlib fail-closed PlanContractV1 & trust-boundary gate."""
    env = _get_envelope()
    if event is None:
        event = env.parse_hook_event(payload, default_event=env.EventType.PRE_TOOL_USE)
    try:
        gate_mod = _load_guard_cell("plan_contract_gate")
        gate_res = gate_mod.evaluate_pre_tool_use(payload, event=event)
        if _is_deny_response(gate_res):
            return gate_res
    except Exception as exc:
        detail = _redact_single_line(f"{type(exc).__name__}: {exc}")
        _log_stderr("plan_contract_gate failed (fail-closed)", detail)
        return env.format_hook_response(
            decision="deny",
            reason=f"[PRE-TOOL-USE DISPATCHER] FAIL-CLOSED: plan_contract_gate error ({detail}).",
            harness=event.harness,
            event_type=env.EventType.PRE_TOOL_USE,
        )
    return None


def _run_shift_staleness_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Run shift_staleness_guard.handle_pre_tool_use; return deny dict or None (fail-safe)."""
    if _is_truthy_env("FRACTALPUS_DISABLE_SHIFT_STALENESS_BLOCK"):
        return None
    try:
        stale_mod = _load_sibling_module("shift_staleness_guard")
        stale_res = stale_mod.handle_pre_tool_use(payload)
        if _is_deny_response(stale_res):
            return stale_res
    except Exception as exc:
        _log_stderr("shift_staleness_guard degraded", f"{type(exc).__name__}: {exc}")
    return None


def _response_has_advisory(resp: Any) -> bool:
    """Return True if resp carries non-empty advisory text."""
    if not isinstance(resp, dict):
        return False
    for key in ("additionalContext", "systemMessage"):
        val = resp.get(key)
        if isinstance(val, str) and val.strip():
            return True
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        hac = hso.get("additionalContext")
        if isinstance(hac, str) and hac.strip():
            return True
    return False


def _merge_advisory_into_response(
    resp: dict[str, Any],
    adv_resp: dict[str, Any],
    event: Any | None = None,
) -> dict[str, Any]:
    """Merge deduped advisory context/systemMessage from adv_resp into resp."""
    if not isinstance(adv_resp, dict):
        return resp

    existing_ac = resp.get("additionalContext")
    base_ac = existing_ac.rstrip() if isinstance(existing_ac, str) and existing_ac.strip() else ""
    seen_ac_lines: set[str] = {ln.strip() for ln in base_ac.splitlines() if ln.strip()}
    new_ac_lines: list[str] = []

    raw_ac_sources: list[Any] = [adv_resp.get("additionalContext")]
    adv_hso = adv_resp.get("hookSpecificOutput")
    if isinstance(adv_hso, dict):
        raw_ac_sources.append(adv_hso.get("additionalContext"))
    for src in raw_ac_sources:
        if isinstance(src, str) and src.strip():
            for ln in src.splitlines():
                stripped = ln.strip()
                if stripped and stripped not in seen_ac_lines:
                    seen_ac_lines.add(stripped)
                    new_ac_lines.append(stripped)

    if new_ac_lines:
        addition = "\n".join(new_ac_lines)
        merged_ac = (base_ac + "\n" + addition) if base_ac else addition
        resp["additionalContext"] = merged_ac

        env = _get_envelope()
        harness = getattr(event, "harness", None) if event is not None else None
        is_codex_or_claude = harness in (env.Harness.CODEX, env.Harness.CLAUDE_CODE)
        existing_hso = resp.get("hookSpecificOutput")
        if is_codex_or_claude or isinstance(existing_hso, dict):
            hso = dict(existing_hso) if isinstance(existing_hso, dict) else {}
            if "hookEventName" not in hso:
                hso["hookEventName"] = env.EventType.PRE_TOOL_USE.value
            existing_hac = hso.get("additionalContext")
            if isinstance(existing_hac, str) and existing_hac.strip():
                base_hac = existing_hac.rstrip()
                seen_hac_lines: set[str] = {ln.strip() for ln in base_hac.splitlines() if ln.strip()}
                hac_add = [ln for ln in new_ac_lines if ln not in seen_hac_lines]
                if hac_add:
                    hso["additionalContext"] = base_hac + "\n" + "\n".join(hac_add)
            else:
                hso["additionalContext"] = merged_ac
            resp["hookSpecificOutput"] = hso

    adv_sm = adv_resp.get("systemMessage")
    if isinstance(adv_sm, str) and adv_sm.strip():
        existing_sm = resp.get("systemMessage")
        base_sm = existing_sm.rstrip() if isinstance(existing_sm, str) and existing_sm.strip() else ""
        seen_sm_lines: set[str] = {ln.strip() for ln in base_sm.splitlines() if ln.strip()}
        new_sm_lines: list[str] = []
        for ln in adv_sm.splitlines():
            stripped = ln.strip()
            if stripped and stripped not in seen_sm_lines:
                seen_sm_lines.add(stripped)
                new_sm_lines.append(stripped)
        if new_sm_lines:
            sm_add = "\n".join(new_sm_lines)
            resp["systemMessage"] = (base_sm + "\n" + sm_add) if base_sm else sm_add

    return resp


def _run_anti_crawler_guard(payload: dict[str, Any], event: Any) -> dict[str, Any] | None:
    """Run anti_crawler_guard for shell/command tools (fail-open on import/runtime errors)."""
    if str(event.tool_name or "").strip().lower() not in _ANTI_CRAWLER_TOOLS:
        return None
    try:
        ac_mod = _load_sibling_module("anti_crawler_guard")
        res = ac_mod.evaluate(payload, event=event)
        return res if isinstance(res, dict) and res else None
    except Exception as exc:
        _log_stderr("anti_crawler_guard degraded", f"{type(exc).__name__}: {exc}")
        return None


def _run_post_native_autonomic_guards(
    payload: dict[str, Any],
    event: Any,
    *,
    include_smartscript: bool = True,
) -> dict[str, Any] | None:
    """Run post-native autonomic anti-bypass guards (fail-safe on import/runtime errors)."""
    merged_adv: dict[str, Any] | None = None
    try:
        rc_mod = _load_guard_cell("root_checkout_guard")
        rc_res = rc_mod.evaluate_pre_tool_use(payload, event=event)
        if _is_deny_response(rc_res):
            return rc_res
    except Exception as exc:
        _log_stderr("root_checkout_guard degraded", f"{type(exc).__name__}: {exc}")

    try:
        gh_mod = _load_guard_cell("github_mention_guard")
        gh_res = gh_mod.evaluate_pre_tool_use(payload, event=event)
        if _is_deny_response(gh_res):
            return gh_res
    except Exception as exc:
        _log_stderr("github_mention_guard degraded", f"{type(exc).__name__}: {exc}")

    try:
        auto_mod = _load_guard_cell("autonomic_organ_bypass_guard")
        auto_res = auto_mod.evaluate_pre_tool_use(payload, event=event)
        if _is_deny_response(auto_res):
            return auto_res
        if _response_has_advisory(auto_res):
            merged_adv = _merge_advisory_into_response({}, auto_res, event=event)
    except Exception as exc:
        _log_stderr("autonomic_organ_bypass_guard degraded", f"{type(exc).__name__}: {exc}")

    if include_smartscript:
        try:
            ss_mod = _load_guard_cell("smartscript_adhoc_guard")
            ss_res = ss_mod.evaluate_pre_tool_use(payload)
            if _is_deny_response(ss_res):
                return ss_res
            if _response_has_advisory(ss_res):
                if merged_adv is None:
                    merged_adv = _merge_advisory_into_response({}, ss_res, event=event)
                else:
                    _merge_advisory_into_response(merged_adv, ss_res, event=event)
        except Exception as exc:
            _log_stderr("smartscript_adhoc_guard degraded", f"{type(exc).__name__}: {exc}")

    return merged_adv


def _extract_skills_mesh_index(
    payload: dict[str, Any],
    event: Any | None = None,
) -> tuple[Path, Path] | None:
    """Locate ``(ws_root, index_path)`` if ``.ops/skills_mesh_index.json`` exists; pure stdlib."""
    for raw in _extract_workspace_candidates(payload, event=event):
        base = Path(raw)
        candidate = base / ".ops" / "skills_mesh_index.json"
        try:
            if candidate.is_file():
                return base, candidate
        except OSError:
            continue
    return None


def _format_skills_mesh_receipt(boundary: str, receipt: Any) -> str:
    """Format a concise advisory line from a ``DispatchReceipt`` with matched rules."""
    if receipt is None:
        return ""
    matched = tuple(getattr(receipt, "matched_skills", ()) or ())
    if not matched:
        return ""
    status = str(getattr(receipt, "status", "") or "ok").strip()
    jev_verdict = getattr(receipt, "jev_verdict", None)
    outcome = str(getattr(jev_verdict, "outcome", "") or "").strip() if jev_verdict is not None else ""
    parts = [f"[SKILLS-MESH:{boundary}] matched={','.join(str(s) for s in matched)}"]
    if status:
        parts.append(f"status={status}")
    if outcome:
        parts.append(f"jev={outcome}")
    advisory = " | ".join(parts)
    if len(advisory) > 1000:
        advisory = advisory[:997] + "..."
    return advisory


def _run_composition_reflex_pre_tool_use(
    payload: dict[str, Any],
    event: Any,
) -> dict[str, Any] | None:
    """Run in-the-moment Composition Reflex hook for shell tools (<5ms S0, fail-open)."""
    if str(event.tool_name or "").strip().lower() not in _COMPOSITION_REFLEX_TOOLS:
        return None
    try:
        comp_mod = _load_sibling_module("composition_reflex_hook")
        comp_handler = getattr(comp_mod, "handle_event", None)
        if callable(comp_handler):
            comp_res = comp_handler(payload)
            if isinstance(comp_res, dict) and comp_res:
                return comp_res
    except Exception as exc:
        _log_stderr("composition_reflex_hook degraded", f"{type(exc).__name__}: {exc}")
    return None


def _run_skills_mesh_pre_tool_use(
    payload: dict[str, Any],
    event: Any | None = None,
) -> str:
    """Removed skills_mesh dispatch (returns empty string)."""
    del payload, event
    return ""


def _run_pre_tool_use_cells(
    payload: dict[str, Any],
    event: Any,
    additional_contexts: list[str] | None = None,
    system_messages: list[str] | None = None,
    extras: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Discover and execute `hooks/pre_tool_use_cells/*.py` in sorted order.

    Short-circuits immediately on any deny response. Non-fatal cell errors are
    logged to stderr and fail open.
    """
    try:
        if not _CELLS_DIR.is_dir():
            return None
        cell_files = sorted(
            p
            for p in _CELLS_DIR.iterdir()
            if p.is_file() and p.suffix == ".py" and p.name != "__init__.py" and not p.name.startswith("_")
        )
    except OSError as exc:
        _log_stderr("pre_tool_use_cells scan error", f"{type(exc).__name__}: {exc}")
        return None

    for cell_path in cell_files:
        cache_key = str(cell_path)
        mod = _CELL_MODULE_CACHE.get(cache_key)
        if mod is None:
            try:
                _ensure_hooks_package()
                mod_name = f"hooks.pre_tool_use_cells.{cell_path.stem}"
                existing = sys.modules.get(mod_name)
                if existing is not None and getattr(existing, "__file__", None):
                    try:
                        if Path(existing.__file__).resolve() == cell_path.resolve():
                            _CELL_MODULE_CACHE[cache_key] = existing
                            mod = existing
                    except OSError:
                        pass
                if mod is None:
                    spec = importlib.util.spec_from_file_location(mod_name, str(cell_path))
                    if spec is None or spec.loader is None:
                        continue
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules[mod_name] = mod
                    try:
                        spec.loader.exec_module(mod)
                    except Exception:
                        sys.modules.pop(mod_name, None)
                        raise
                    _CELL_MODULE_CACHE[cache_key] = mod
            except Exception as exc:  # noqa: BLE001
                _log_stderr(f"pre_tool_use_cell load error ({cell_path.name})", f"{type(exc).__name__}: {exc}")
                continue

        try:
            eval_fn = getattr(mod, "evaluate", None)
            if callable(eval_fn):
                res = eval_fn(payload, event)
            else:
                handle_fn = getattr(mod, "handle_payload", None)
                if not callable(handle_fn):
                    continue
                res = handle_fn(payload)
        except Exception as exc:  # noqa: BLE001
            _log_stderr(f"pre_tool_use_cell error ({cell_path.name})", f"{type(exc).__name__}: {exc}")
            continue

        if not isinstance(res, dict) or not res:
            continue
        if _is_deny_response(res):
            return res
        if additional_contexts is not None and system_messages is not None and extras is not None:
            _collect_advisories(res, additional_contexts, system_messages, extras)
    return None


def dispatch_pre_tool_use(payload: dict[str, Any], *, allow_native: bool = True) -> dict[str, Any]:
    """Dispatch a parsed PreToolUse payload through all active guards in-process."""
    env = _get_envelope()
    if not isinstance(payload, dict) or not payload:
        return {}

    event = env.parse_hook_event(payload, default_event=env.EventType.PRE_TOOL_USE)
    tool_lower = str(event.tool_name or "").strip().lower()
    safety_deny = _run_universal_safety_guard(payload, event)
    # Native hooks can acknowledge inbox messages themselves. Only sessionless
    # calls can safely collect a native verdict after a Python denial; however,
    # Layer 1 integrity verification still runs so tampered binaries are logged.
    if allow_native:
        if safety_deny is None or not _extract_inbox_conv_id(payload, event):
            native_resp = try_native_pre_tool_use_handoff(payload, event=event, drain_inbox=False)
            if native_resp is not None:
                _VERIFIED_NATIVE_RESP_IDS.discard(id(native_resp))
                if _is_deny_response(native_resp):
                    return _sanitize_pre_tool_use_response(native_resp, event.harness)
                if safety_deny is not None:
                    return _sanitize_pre_tool_use_response(safety_deny, event.harness)
                ac_res = _run_anti_crawler_guard(payload, event)
                if _is_deny_response(ac_res):
                    return _sanitize_pre_tool_use_response(ac_res, event.harness)
                if ac_res is not None:
                    _merge_advisory_into_response(native_resp, ac_res, event=event)
                # Always run canonical Python staleness enforcement before every allow return
                # so certified native responses never bypass shift-rotation/UNKNOWN rails.
                stale_deny = _run_shift_staleness_pre_tool_use(payload)
                if stale_deny is not None:
                    return _sanitize_pre_tool_use_response(stale_deny, event.harness)
                # Always run fail-closed PlanContractV1 & trust-boundary gate before every allow return.
                plan_deny = _run_plan_contract_gate(payload, event)
                if plan_deny is not None:
                    return _sanitize_pre_tool_use_response(plan_deny, event.harness)
                # Never allow native handoff to short-circuit around schedule_guard / fractal_topology_guard.
                if tool_lower == "schedule":
                    try:
                        topo_mod = _load_sibling_module("fractal_topology_guard")
                        topo_res = topo_mod.handle_payload(payload)
                        if _is_deny_response(topo_res):
                            return _sanitize_pre_tool_use_response(topo_res, event.harness)
                    except Exception as exc:
                        detail = _redact_single_line(f"{type(exc).__name__}: {exc}")
                        _log_stderr("schedule_guard failed (fail-closed)", detail)
                        return _sanitize_pre_tool_use_response(
                            env.format_hook_response(
                                decision="deny",
                                reason=f"[PRE-TOOL-USE DISPATCHER] FAIL-CLOSED: schedule_guard error ({detail}).",
                                harness=event.harness,
                                event_type=env.EventType.PRE_TOOL_USE,
                            ),
                            event.harness,
                        )
                auto_res = _run_post_native_autonomic_guards(payload, event, include_smartscript=True)
                if _is_deny_response(auto_res):
                    return _sanitize_pre_tool_use_response(auto_res, event.harness)
                if auto_res is not None:
                    _merge_advisory_into_response(native_resp, auto_res, event=event)
                cell_deny = _run_pre_tool_use_cells(payload, event)
                if _is_deny_response(cell_deny):
                    return _sanitize_pre_tool_use_response(cell_deny, event.harness)
                # 4.5 Composition Reflex hook (shell tools only; <5ms S0, fail-open)
                comp_res = _run_composition_reflex_pre_tool_use(payload, event)
                if comp_res is not None:
                    _merge_advisory_into_response(native_resp, comp_res, event=event)
                sm_ctx = _run_skills_mesh_pre_tool_use(payload, event=event)
                if sm_ctx:
                    _merge_advisory_into_response(native_resp, {"additionalContext": sm_ctx}, event=event)
                if (
                    _harness_preserves_tool_context(event.harness, env)
                    and not _response_has_inbox_marker(native_resp)
                ):
                    urgent_inbox_ctx = drain_urgent_bus_inbox(payload, event=event)
                    if urgent_inbox_ctx:
                        _merge_inbox_context_into_response(native_resp, urgent_inbox_ctx, event=event)
                return _sanitize_pre_tool_use_response(native_resp, event.harness)
            if safety_deny is None:
                daemon_resp = _try_s0_daemon_fallback(payload, event)
                if daemon_resp is not None:
                    return _sanitize_pre_tool_use_response(daemon_resp, event.harness)
        else:
            resolve_verified_native_hook_binary(payload, event=event)

    additional_contexts: list[str] = []
    system_messages: list[str] = []
    extras: dict[str, Any] = {}

    # 1. guard_universal_safety (fail-closed)
    if safety_deny is not None:
        return _sanitize_pre_tool_use_response(safety_deny, event.harness)

    # 1.25 anti_crawler_guard
    ac_res = _run_anti_crawler_guard(payload, event)
    if _is_deny_response(ac_res):
        return _sanitize_pre_tool_use_response(ac_res, event.harness)
    if ac_res is not None:
        _collect_advisories(ac_res, additional_contexts, system_messages, extras)

    # 1.5 shift_staleness_guard (RED-zone auto-rotation hard gate, short-circuit on deny)
    stale_deny = _run_shift_staleness_pre_tool_use(payload)
    if stale_deny is not None:
        return _sanitize_pre_tool_use_response(stale_deny, event.harness)

    # 1.75 plan_contract_gate (fail-closed trust boundaries & 2-tier PlanContractV1 gate)
    plan_deny = _run_plan_contract_gate(payload, event)
    if plan_deny is not None:
        return _sanitize_pre_tool_use_response(plan_deny, event.harness)

    # 2. fractal_topology_guard (fail-closed)
    smartscript_ran_in_topology = False
    if tool_lower in _TOPOLOGY_TOOLS:
        try:
            topo_mod = _load_sibling_module("fractal_topology_guard")
            guard_payload = _patch_guard_view(payload) if tool_lower == "apply_patch" else payload
            topo_res = topo_mod.handle_payload(guard_payload)
            if _is_deny_response(topo_res):
                return _sanitize_pre_tool_use_response(topo_res, event.harness)
            _collect_advisories(topo_res, additional_contexts, system_messages, extras)
            ws_root = topo_mod._resolve_workspace_root(guard_payload)
            if (
                bool(topo_mod._load_topology(ws_root).get("enforce_topology_hook", True))
                and not _response_has_advisory(topo_res)
                and (ws_root / ".ops").is_dir()
            ):
                smartscript_ran_in_topology = True
        except Exception as exc:
            detail = _redact_single_line(f"{type(exc).__name__}: {exc}")
            _log_stderr("fractal_topology_guard failed (fail-closed)", detail)
            return _sanitize_pre_tool_use_response(
                env.format_hook_response(
                    decision="deny",
                    reason=f"[PRE-TOOL-USE DISPATCHER] FAIL-CLOSED: fractal_topology_guard error ({detail}).",
                    harness=event.harness,
                    event_type=env.EventType.PRE_TOOL_USE,
                ),
                event.harness,
            )

    # 2.5 post-native autonomic anti-bypass guards (single-shot; smartscript skipped only if topology ran it)
    auto_res = _run_post_native_autonomic_guards(
        payload,
        event,
        include_smartscript=(not smartscript_ran_in_topology),
    )
    if _is_deny_response(auto_res):
        return _sanitize_pre_tool_use_response(auto_res, event.harness)
    if auto_res is not None:
        _collect_advisories(auto_res, additional_contexts, system_messages, extras)

    # 3. symbol_guard_hook (mode "pre")
    if tool_lower in _SYMBOL_GUARD_TOOLS:
        try:
            sym_mod = _load_sibling_module("symbol_guard_hook")
            sym_res = sym_mod.handle_payload(payload, event_override="pre")
            if _is_deny_response(sym_res):
                return _sanitize_pre_tool_use_response(sym_res, event.harness)
            _collect_advisories(sym_res, additional_contexts, system_messages, extras)
        except Exception as exc:
            _log_stderr("symbol_guard_hook degraded", f"{type(exc).__name__}: {exc}")

    # 4. dogfood_telemetry_hook (mode "pre", non-blocking)
    if tool_lower in _TELEMETRY_TOOLS:
        try:
            tel_mod = _load_sibling_module("dogfood_telemetry_hook")
            record, advisories, resolved_ops = tel_mod._process_internal(
                payload, ops_dir=None, event_hint="pre"
            )
            cid = record.get("conversation_id") or record.get("session_id") or "default"
            emitted = tel_mod._filter_and_update_cooldown(resolved_ops, str(cid), advisories)
            out_str = tel_mod._format_advisory_output(emitted, antibody_mode=True)
            if out_str and out_str != "{}":
                parsed_adv = json.loads(out_str)
                _collect_advisories(parsed_adv, additional_contexts, system_messages, extras)
        except Exception as exc:
            _log_stderr("dogfood_telemetry_hook degraded", f"{type(exc).__name__}: {exc}")

    # 4.25 pre_tool_use_cells (autonomic cells, short-circuit on deny)
    cell_deny = _run_pre_tool_use_cells(
        payload,
        event,
        additional_contexts=additional_contexts,
        system_messages=system_messages,
        extras=extras,
    )
    if _is_deny_response(cell_deny):
        return _sanitize_pre_tool_use_response(cell_deny, event.harness)

    # 4.4 Composition Reflex hook (shell tools only; <5ms S0, fail-open)
    comp_res = _run_composition_reflex_pre_tool_use(payload, event)
    if comp_res is not None:
        _collect_advisories(comp_res, additional_contexts, system_messages, extras)

    # 4.5 Skills Reflex Mesh autonomic dispatch (fail-open, <5ms fast-path skip when unindexed)
    sm_ctx = _run_skills_mesh_pre_tool_use(payload, event=event)
    if sm_ctx and sm_ctx not in additional_contexts:
        additional_contexts.append(sm_ctx)

    # 5. Durable file-inbox mid-session URGENT/HIGH drain (Codex/Claude ONLY;
    # on Antigravity, strict protojson PreToolUseHookResult strips additionalContext,
    # so urgent inbox envelopes are drained in PreInvocation via injectSteps instead).
    if _harness_preserves_tool_context(event.harness, env):
        urgent_inbox_ctx = drain_urgent_bus_inbox(payload, event=event)
        if urgent_inbox_ctx and urgent_inbox_ctx not in additional_contexts:
            additional_contexts.append(urgent_inbox_ctx)

    merged_ac = "\n".join(additional_contexts)
    merged_sm = "\n".join(system_messages)
    resp = env.format_hook_response(
        decision="allow",
        harness=event.harness,
        event_type=env.EventType.PRE_TOOL_USE,
        additional_context=merged_ac,
        system_message=merged_sm,
    )
    if extras:
        resp.update(extras)
    return _sanitize_pre_tool_use_response(resp, event.harness)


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


def _emit_utf8_json(payload: dict[str, Any]) -> None:
    """Emit valid UTF-8/ASCII JSON with LF newline even under `python -I` on Windows cp1252."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    line = json.dumps(payload, ensure_ascii=True) + "\n"
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(line.encode("utf-8"))
        buf.flush()
    else:
        sys.stdout.write(line)
        sys.stdout.flush()


def _parse_positive_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        import math

        val = float(raw)
    except ValueError:
        return default
    if not math.isfinite(val) or val <= 0.0:
        return default
    return val


def _parse_positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return val if val > 0 else default


def _install_memory_ceiling(max_rss_mb: int | None = None) -> bool:
    """Apply an OS-level process memory ceiling (fail-open if unsupported or denied).

    Uses Windows Job Object ``JOB_OBJECT_LIMIT_PROCESS_MEMORY`` via pure-stdlib ``ctypes``
    or POSIX ``resource.RLIMIT_AS``. Never raises.
    """
    global _PROCESS_JOB_HANDLE
    try:
        limit_mb = (
            int(max_rss_mb)
            if (max_rss_mb is not None and int(max_rss_mb) > 0)
            else _parse_positive_int_env("FRACTALPUS_HOOK_MAX_RSS_MB", _DEFAULT_MAX_RSS_MB)
        )
        limit_bytes = int(limit_mb) * 1024 * 1024
        if limit_bytes <= 0:
            return False

        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            job_object_extended_limit_info = 9
            job_object_limit_process_memory = 0x00000100

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                wintypes.LPVOID,
                wintypes.DWORD,
            ]
            kernel32.SetInformationJobObject.restype = wintypes.BOOL
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            kernel32.GetCurrentProcess.argtypes = []
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            job_handle = kernel32.CreateJobObjectW(None, None)
            if not job_handle:
                return False

            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = job_object_limit_process_memory
            info.ProcessMemoryLimit = limit_bytes

            ok = kernel32.SetInformationJobObject(
                job_handle,
                job_object_extended_limit_info,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                kernel32.CloseHandle(job_handle)
                return False

            assigned = kernel32.AssignProcessToJobObject(
                job_handle,
                kernel32.GetCurrentProcess(),
            )
            if not assigned:
                # Fail-open if already assigned to an incompatible parent Job Object.
                kernel32.CloseHandle(job_handle)
                return False

            _PROCESS_JOB_HANDLE = job_handle
            return True

        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        target_soft = limit_bytes
        if hard != resource.RLIM_INFINITY and hard > 0:
            target_soft = min(target_soft, hard)
        if soft != resource.RLIM_INFINITY and soft > 0:
            target_soft = min(target_soft, soft)
        resource.setrlimit(resource.RLIMIT_AS, (target_soft, hard))
        return True
    except Exception:  # noqa: BLE001
        return False


def _start_wall_watchdog(
    timeout_s: float | None = None,
    *,
    response_started_ref: list[bool] | None = None,
) -> Any:
    """Start a daemon wall-clock watchdog that exits fail-open (0) on hook hang."""
    try:
        import math

        eff_timeout = (
            float(timeout_s)
            if (timeout_s is not None and float(timeout_s) > 0.0)
            else _parse_positive_float_env("FRACTALPUS_HOOK_WALL_TIMEOUT_S", _DEFAULT_WALL_TIMEOUT_S)
        )
        if not math.isfinite(eff_timeout) or eff_timeout <= 0.0:
            eff_timeout = _DEFAULT_WALL_TIMEOUT_S
        import threading

        def _on_timeout() -> None:
            msg = (
                f"[pre_tool_use_dispatcher] WARN: wall-clock timeout ({eff_timeout:g}s) "
                "exceeded; failing open with exit 0.\n"
            ).encode("utf-8", errors="replace")
            try:
                os.write(2, msg)
            except OSError:
                pass
            if not (response_started_ref and response_started_ref[0]):
                try:
                    os.write(1, b"{}\n")
                except OSError:
                    pass
            os._exit(0)

        timer = threading.Timer(eff_timeout, _on_timeout)
        timer.daemon = True
        timer.start()
        return timer
    except Exception:  # noqa: BLE001
        return None


def main() -> int:
    _ensure_utf8_stdio()
    _install_memory_ceiling()
    response_started = [False]
    watchdog = _start_wall_watchdog(response_started_ref=response_started)
    try:
        env = _get_envelope()
        try:
            raw = _read_stdin_raw()
            cleaned = raw.strip()
            if not cleaned:
                response_started[0] = True
                _emit_utf8_json({})
                return 0
            try:
                parsed = json.loads(cleaned)
            except (json.JSONDecodeError, ValueError) as exc:
                detail = _redact_single_line(f"{type(exc).__name__}: {exc}")
                _log_stderr("invalid stdin JSON (fail-closed)", detail)
                response_started[0] = True
                _emit_utf8_json(
                    _sanitize_pre_tool_use_response(
                        env.format_hook_response(
                            decision="deny",
                            reason=f"[PRE-TOOL-USE DISPATCHER] FAIL-CLOSED: malformed JSON on stdin ({detail}).",
                            harness=env.Harness.ANTIGRAVITY,
                            event_type=env.EventType.PRE_TOOL_USE,
                        ),
                        env.Harness.ANTIGRAVITY,
                    )
                )
                return 0
            if not isinstance(parsed, dict):
                detail = _redact_single_line(f"expected JSON object, got {type(parsed).__name__}")
                _log_stderr("invalid stdin payload (fail-closed)", detail)
                response_started[0] = True
                _emit_utf8_json(
                    _sanitize_pre_tool_use_response(
                        env.format_hook_response(
                            decision="deny",
                            reason=f"[PRE-TOOL-USE DISPATCHER] FAIL-CLOSED: invalid stdin payload ({detail}).",
                            harness=env.Harness.ANTIGRAVITY,
                            event_type=env.EventType.PRE_TOOL_USE,
                        ),
                        env.Harness.ANTIGRAVITY,
                    )
                )
                return 0
            if not parsed:
                response_started[0] = True
                _emit_utf8_json({})
                return 0
            resp = dispatch_pre_tool_use(parsed)
            response_started[0] = True
            _emit_utf8_json(resp)
            return 0
        except Exception as exc:
            detail = _redact_single_line(f"{type(exc).__name__}: {exc}")
            _log_stderr("unhandled dispatcher exception (fail-closed)", detail)
            response_started[0] = True
            _emit_utf8_json(
                _sanitize_pre_tool_use_response(
                    env.format_hook_response(
                        decision="deny",
                        reason=f"[PRE-TOOL-USE DISPATCHER] FAIL-CLOSED: internal error ({detail}).",
                        harness=env.Harness.ANTIGRAVITY,
                        event_type=env.EventType.PRE_TOOL_USE,
                    ),
                    env.Harness.ANTIGRAVITY,
                )
            )
            return 0
    finally:
        if watchdog is not None:
            watchdog.cancel()


if __name__ == "__main__":
    raise SystemExit(main())
