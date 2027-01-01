"""Antigravity PreInvocation hook: Automatic DRY Role+LevelN Post-Compaction Prompt (PCP) Recovery.

Sole alert owner for compaction (`SYSTEM` `CHECKPOINT`) events. Fires before EVERY model
invocation (including mid-turn `invocationNum > 0`, because Antigravity compaction frequently
fires right after a tool result!):

  - Normal calls (no new `SYSTEM` `CHECKPOINT` `status=="DONE"` in `transcript.jsonl`):
      O(1) stat + incremental byte-offset scan (`< 1 ms` in-process; ~100 ms cold Python spawn
      on Windows) -> returns `{}` (`0` injected tokens).
  - First call after `CHECKPOINT #1`:
      Compiles the DRY Role + LevelN + Project + Shift Card + Live Pins PCP via `pcp_engine`
      and injects it via strict Antigravity protojson `PreInvocationHookResult`.
  - First call after `CHECKPOINT #2+` (or configured `pcp_rotation_compactions` threshold):
      Injects the compiled DRY PCP PLUS `[SHIFT_ROTATION_TRIGGER]`
      ("Excellent work. Your shift is over. The mission continues.").
  - Tracks transcript head fingerprint + seen checkpoint IDs in `.pcp_state.json` (with
    fallback temp state if `artifactDirectoryPath` is unwritable) so replacement transcripts
    re-trigger cleanly while normal subsequent turns debounce to `{}`.
"""
from __future__ import annotations

import contextlib
import glob as _glob
import importlib.util
import json
import os
import posixpath
import re
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_HOOKS_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _HOOKS_DIR.parent / "scripts"
_HOOK_ENVELOPE_MOD: Any = None
_PCP_ENGINE_MOD: Any = None
_AUTONOMIC_BOOTSTRAP_MOD: Any = None
_IN_WARN_DEGRADED: bool = False


def _redact_diag(text: str, max_len: int = 240) -> str:
    env = _HOOK_ENVELOPE_MOD if _IN_WARN_DEGRADED else _get_hook_envelope()
    if env is not None:
        redact_fn = getattr(env, "redact_secret_text", None)
        if callable(redact_fn):
            try:
                return " ".join(str(redact_fn(text, max_len=max_len)).replace("\r", " ").replace("\n", " ").split())[:max_len]
            except (TypeError, ValueError, AttributeError, RuntimeError):
                pass
    one_line = " ".join(str(text).replace("\r", " ").replace("\n", " ").split())
    return one_line[:max_len]


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError, OSError):
                pass


def _warn_degraded(context: str, exc: BaseException) -> None:
    """Emit a concise, single-line, secret-redacted degradation warning to stderr."""
    global _IN_WARN_DEGRADED
    if os.environ.get("FRACTALPUS_HOOK_QUIET_DEGRADED") == "1":
        return
    if _IN_WARN_DEGRADED:
        return
    _IN_WARN_DEGRADED = True
    try:
        if hasattr(sys.stderr, "reconfigure"):
            try:
                sys.stderr.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError, OSError):
                pass
        env = _HOOK_ENVELOPE_MOD
        if env is None and not context.startswith("hook_envelope."):
            env = _get_hook_envelope()
        if env is not None:
            redact_fn = getattr(env, "redact_secret_text", None)
            if callable(redact_fn):
                try:
                    detail = str(redact_fn(str(exc), max_len=160))
                except (TypeError, ValueError, AttributeError, RuntimeError):
                    detail = str(exc)
            else:
                detail = str(exc)
        else:
            detail = str(exc)
        detail = " ".join(detail.replace("\r", " ").replace("\n", " ").split())[:160]
        sys.stderr.write(f"[pcp_recovery_hook] degraded ({context}): {type(exc).__name__}: {detail}\n")
    except OSError:
        pass
    finally:
        _IN_WARN_DEGRADED = False


def _get_hook_envelope() -> Any:
    """Lazy-load sibling `hooks/_hook_envelope.py` without requiring PYTHONPATH."""
    global _HOOK_ENVELOPE_MOD
    if _HOOK_ENVELOPE_MOD is not None:
        return _HOOK_ENVELOPE_MOD
    existing = sys.modules.get("_hook_envelope")
    if existing is not None:
        _HOOK_ENVELOPE_MOD = existing
        return existing
    env_path = _HOOKS_DIR / "_hook_envelope.py"
    if not env_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("_hook_envelope", env_path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules["_hook_envelope"] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            sys.modules.pop("_hook_envelope", None)
            _warn_degraded("hook_envelope.exec", exc)
            return None
        _HOOK_ENVELOPE_MOD = module
        return module
    except Exception as exc:
        _warn_degraded("hook_envelope.load", exc)
        return None


def _load_script_module(name: str) -> Any:
    """Load a sibling script module via `_hook_envelope` when available, else directly."""
    env = _get_hook_envelope()
    if env is not None:
        loader = getattr(env, "load_script_module", None)
        if callable(loader):
            return loader(name)
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    path = _SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load script module {name!r} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


def _get_pcp_engine() -> Any:
    """Lazy-load `scripts/pcp_engine.py` on first use (never at import time)."""
    global _PCP_ENGINE_MOD
    if _PCP_ENGINE_MOD is not None:
        return _PCP_ENGINE_MOD
    _PCP_ENGINE_MOD = _load_script_module("pcp_engine")
    return _PCP_ENGINE_MOD


def _load_autonomic_bootstrap() -> Any:
    """Lazy-load `fractalpus.ghost_hands.autonomic_bootstrap` without mutating `sys.path`."""
    global _AUTONOMIC_BOOTSTRAP_MOD
    if _AUTONOMIC_BOOTSTRAP_MOD is not None:
        return _AUTONOMIC_BOOTSTRAP_MOD

    existing_pkg = sys.modules.get("fractalpus.ghost_hands.autonomic_bootstrap")
    if existing_pkg is not None:
        _AUTONOMIC_BOOTSTRAP_MOD = existing_pkg
        return existing_pkg

    mod_name = "_gh4_autonomic_bootstrap"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        _AUTONOMIC_BOOTSTRAP_MOD = existing
        return existing

    mod_path = Path(__file__).resolve().parent.parent / "fractalpus" / "ghost_hands" / "autonomic_bootstrap.py"
    if mod_path.is_file():
        try:
            spec = importlib.util.spec_from_file_location(mod_name, mod_path)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop(mod_name, None)
                    raise
                _AUTONOMIC_BOOTSTRAP_MOD = mod
                return mod
        except Exception as exc:
            _warn_degraded("autonomic_bootstrap.load", exc)

    return None


def build_ghost_hands_readiness_hint(ws_root: Path | None) -> str:
    """Return a compact `<15ms` Ghost Hands readiness hint for `ws_root`, or `""`."""
    if ws_root is None:
        return ""
    mod = _load_autonomic_bootstrap()
    if mod is None:
        return ""
    fmt_fn = getattr(mod, "format_ghost_hands_hint", None)
    if not callable(fmt_fn):
        return ""
    try:
        res = fmt_fn(ws_root, use_cache=True, probe_cdp_socket=False)
    except Exception as exc:
        _warn_degraded("ghost_hands_hint", exc)
        return ""
    return str(res or "").strip()


_PORTAL_COMPOSER_MOD: Any = None


def _load_portal_composer() -> Any:
    """Lazy-load `fractalpus.portal_composer` without mutating `sys.path`."""
    global _PORTAL_COMPOSER_MOD
    if _PORTAL_COMPOSER_MOD is not None:
        return _PORTAL_COMPOSER_MOD

    existing_pkg = sys.modules.get("fractalpus.portal_composer")
    if existing_pkg is not None:
        _PORTAL_COMPOSER_MOD = existing_pkg
        return existing_pkg

    mod_name = "_fractalpus_portal_composer"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        _PORTAL_COMPOSER_MOD = existing
        return existing

    mod_path = Path(__file__).resolve().parent.parent / "fractalpus" / "portal_composer.py"
    if mod_path.is_file():
        try:
            spec = importlib.util.spec_from_file_location(mod_name, mod_path)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop(mod_name, None)
                    raise
                _PORTAL_COMPOSER_MOD = mod
                return mod
        except Exception as exc:
            _warn_degraded("portal_composer.load", exc)

    try:
        from fractalpus import portal_composer as _mod

        _PORTAL_COMPOSER_MOD = _mod
        return _mod
    except ImportError:
        return None
    except Exception as exc:
        _warn_degraded("portal_composer.import", exc)
        return None


def build_portal_skill_reflex_hint(ws_root: Path | None, task_context: str = "") -> str:
    """Return a concise 1-line `[PORTAL-REFLEX]` hint (<15ms, zero network/subprocess) or `""`."""
    if ws_root is None:
        return ""
    mod = _load_portal_composer()
    if mod is None:
        return ""
    fn = getattr(mod, "select_autonomic_skill_reflexes", None)
    if not callable(fn):
        return ""
    try:
        capsule = fn(
            repo_root=ws_root,
            task_context=task_context,
            evaluator=None,
            max_skills=2,
            max_combos=1,
            max_chars=240,
        )
    except Exception as exc:
        _warn_degraded("portal_reflex_hint", exc)
        return ""
    skills = getattr(capsule, "active_skills", ()) or ()
    if not skills:
        return ""
    skill_ids = ",".join(str(getattr(s, "skill_id", "")).strip() for s in skills[:2] if getattr(s, "skill_id", ""))
    if not skill_ids:
        return ""
    reason = " ".join(str(getattr(skills[0], "trigger_reason", "") or "").split())
    line = f"[PORTAL-REFLEX] {skill_ids}: {reason}" if reason else f"[PORTAL-REFLEX] {skill_ids}"
    return line[:220]


def _emit_response(payload: dict[str, Any], *, flush: bool = True) -> None:
    _ensure_utf8_stdio()
    sys.stdout.write(json.dumps(payload, ensure_ascii=True))
    if flush:
        sys.stdout.flush()


SCHEMA_VERSION = "1.2"
_MAX_PENDING_CI_CHECKS = 64
_MAX_TOUCHED_FILES = 15
_MAX_RECENT_FAILURES = 5
_MAX_FAILURE_CMD_CHARS = 120
_MAX_COMPACTION_TRAIL_CHARS = 780
_MAX_PORTFOLIO_ANCHOR_CHARS = 800
_PORTFOLIO_CACHE_STALE_SEC = 3600
_ATOMIC_REPLACE_ATTEMPTS = 5
_ATOMIC_REPLACE_BASE_SLEEP = 0.05
_WIN_SHARING_ERRS: frozenset[int] = frozenset({5, 32, 33})
_MAX_STATE_INT = 10_000_000_000
_MAX_TELEMETRY_SCAN_BYTES = 2 * 1024 * 1024
_WATCH_RESTORE_COOLDOWN_S = 60.0
_INBOX_LOCK_TIMEOUT_S = 0.15

_COMMAND_TOOL_NAMES: frozenset[str] = frozenset({
    "run_command",
    "bash",
    "shell",
    "exec_command",
    "terminal",
    "powershell",
    "cmd",
})
_COMMAND_ARG_KEYS: tuple[str, ...] = ("CommandLine", "command", "cmd", "command_line", "Command")
_FILE_EDIT_TOOL_NAMES: frozenset[str] = frozenset({
    "write_file",
    "write_to_file",
    "edit_file",
    "write",
    "edit",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_patch",
})
_PATH_ARG_KEYS: tuple[str, ...] = ("Path", "path", "file_path", "TargetFile", "target_file")
_PATCH_ARG_KEYS: tuple[str, ...] = ("patch", "content", "input")

_OPS_CMD_RE = re.compile(
    r"(?:"
    r"\bgh_board\.py\b"
    r"|\bcheck_public_hygiene\.py\b"
    r"|\bpytest\b"
    r"|\bunittest\b"
    r"|\bgh\s+(?:pr|issue|run)\b"
    r"|\bgit\s+(?:-[Cc]\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s+)*(?:status|diff|log|add|commit|push)\b"
    r"|--self-test\b"
    r")",
    re.IGNORECASE,
)
_ORG_BUS_LAUNCH_RE = re.compile(r"\borg_bus\.py\b.{0,120}\blaunch\w*", re.IGNORECASE)
_ORG_BUS_OPS_RE = re.compile(
    r"\borg_bus\.py\b.{0,120}\b(?:validate|watch|retire|close-wave|blackboard)\b",
    re.IGNORECASE,
)
_CI_CMD_RE = re.compile(
    r"(?:\bpytest\b|\bunittest\b|\bcheck_public_hygiene\.py\b|\bgh\s+run\b|\bgh\s+pr\s+checks\b|--self-test\b)",
    re.IGNORECASE,
)
_OPS_TARGET_PATH_RE = re.compile(r"(?:^|/)(?:\.ops(?:/|$)|done\.json$|shift_handoff\.[^/]+$)", re.IGNORECASE)
_PATCH_TARGET_RE = re.compile(r"^\*\*\*\s+(?:Add File|Update File|Delete File|Move to):\s*(.+?)\s*$", re.MULTILINE)


def _safe_cid(conversation_id: str) -> str:
    env = _get_hook_envelope()
    if env is not None:
        fn = getattr(env, "safe_cid", None)
        if callable(fn):
            try:
                return str(fn(conversation_id))
            except Exception as exc:
                _warn_degraded("hook_envelope.safe_cid", exc)
    cid = str(conversation_id or "default").strip() or "default"
    return "".join(ch for ch in cid if ch.isalnum() or ch in ("-", "_"))[:64] or "default"


def _extract_conv_id(payload: dict[str, Any]) -> str:
    env = _get_hook_envelope()
    if env is not None:
        parse_fn = getattr(env, "parse_hook_event", None)
        event_enum = getattr(env, "EventType", None)
        if callable(parse_fn) and event_enum is not None:
            try:
                ev = parse_fn(payload, default_event=event_enum.PRE_INVOCATION)
                for attr in ("conversation_id", "session_id"):
                    val = getattr(ev, attr, "")
                    if isinstance(val, str) and val.strip():
                        return val.strip()
            except Exception as exc:
                _warn_degraded("hook_envelope.extract_conv_id", exc)
    for key in ("conversationId", "conversation_id", "session_id"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_transcript_path(payload: dict[str, Any]) -> str:
    env = _get_hook_envelope()
    if env is not None:
        parse_fn = getattr(env, "parse_hook_event", None)
        event_enum = getattr(env, "EventType", None)
        if callable(parse_fn) and event_enum is not None:
            try:
                ev = parse_fn(payload, default_event=event_enum.PRE_INVOCATION)
                val = getattr(ev, "transcript_path", "")
                if isinstance(val, str) and val.strip():
                    return val.strip()
            except Exception as exc:
                _warn_degraded("hook_envelope.extract_transcript_path", exc)
    for key in ("transcriptPath", "transcript_path"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _detect_harness(payload: dict[str, Any]) -> Any:
    env = _get_hook_envelope()
    if env is not None:
        detect_fn = getattr(env, "detect_harness", None)
        if callable(detect_fn):
            try:
                return detect_fn(payload)
            except Exception as exc:
                _warn_degraded("hook_envelope.detect_harness", exc)
    return None


def _format_system_message(payload: dict[str, Any], message: str) -> dict[str, Any]:
    env = _get_hook_envelope()
    if env is not None:
        fmt_fn = getattr(env, "format_hook_response", None)
        event_enum = getattr(env, "EventType", None)
        harness_enum = getattr(env, "Harness", None)
        if callable(fmt_fn) and event_enum is not None and harness_enum is not None:
            harness = _detect_harness(payload) or harness_enum.ANTIGRAVITY
            try:
                return fmt_fn(
                    harness=harness,
                    event_type=event_enum.PRE_INVOCATION,
                    system_message=message,
                )
            except Exception as exc:
                _warn_degraded("hook_envelope.format_system_message", exc)
    return {
        "injectSteps": [{"systemMessage": {"systemMessage": message}}],
        "terminationBehavior": "",
    }


def _is_int_not_bool(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _sanitize_nonneg_int(val: Any, default: int = 0, max_val: int = _MAX_STATE_INT) -> int:
    if not _is_int_not_bool(val):
        return default
    if val < 0 or val > max_val:
        return default
    return val


def _dedupe_strs(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item:
            continue
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _norm_fs_path(raw: str) -> str:
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if not s:
        return ""
    return os.path.normcase(os.path.normpath(s))


def _unwrap_arg_str(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                return decoded
        except (json.JSONDecodeError, ValueError, TypeError):
            pass
    return val


def _primary_and_fallback_state_files(payload: dict[str, Any]) -> list[Path]:
    safe_cid = _safe_cid(_extract_conv_id(payload) or "default")
    out: list[Path] = []
    art = payload.get("artifactDirectoryPath")
    if isinstance(art, str) and art.strip():
        out.append(Path(art) / "scratch" / ".pcp_state.json")
    out.append(Path(tempfile.gettempdir()) / f"fractalpus_pcp_state_{safe_cid}.json")
    return out


def _default_state(conv_id: str, transcript_path: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "conversation_id": conv_id,
        "transcript_path": transcript_path,
        "fingerprint": "",
        "last_offset": 0,
        "checkpoint_ids": [],
        "injected_checkpoint_ids": [],
        "checkpoint_count": 0,
        "rotation_triggered_at_count": 0,
        "last_injected_utc": "",
        "compactions": 0,
        "steps": 0,
        "ops_steps": 0,
        "strategy_steps": 0,
        "pending_ci_checks": [],
        "pending_commands": [],
        "touched_files": [],
        "recent_failures": [],
        "ci_commands_seen": 0,
        "ci_failed_count": 0,
        "ci_caught": None,
        "ci_failed": None,
        "ci_passed": None,
        "telemetry_emitted_sig": "",
    }


def _reset_telemetry_accumulators(state: dict[str, Any]) -> None:
    state["compactions"] = 0
    state["steps"] = 0
    state["ops_steps"] = 0
    state["strategy_steps"] = 0
    state["pending_ci_checks"] = []
    state["pending_commands"] = []
    state["touched_files"] = []
    state["recent_failures"] = []
    state["ci_commands_seen"] = 0
    state["ci_failed_count"] = 0
    state["ci_caught"] = None
    state["ci_failed"] = None
    state["ci_passed"] = None
    state["telemetry_emitted_sig"] = ""


def _normalize_touched_path(raw_path: str) -> str:
    norm = raw_path.replace("\\", "/").strip()
    if not norm:
        return ""
    norm = posixpath.normpath(norm)
    if norm == ".":
        return ""
    return norm


def _record_touched_file(touched: list[str], raw_path: str) -> None:
    norm = _normalize_touched_path(raw_path)
    if not norm:
        return
    if norm in touched:
        touched.remove(norm)
    touched.append(norm)
    if len(touched) > _MAX_TOUCHED_FILES:
        del touched[:-_MAX_TOUCHED_FILES]


def _normalize_command_text(cmd_text: str) -> str:
    return " ".join(cmd_text.split())[:_MAX_FAILURE_CMD_CHARS]


def _align_pending_queues(pending_ci: list[bool], pending_cmds: list[str]) -> tuple[list[bool], list[str]]:
    if len(pending_ci) > _MAX_PENDING_CI_CHECKS and len(pending_cmds) > _MAX_PENDING_CI_CHECKS:
        pending_ci = pending_ci[-_MAX_PENDING_CI_CHECKS:]
        pending_cmds = pending_cmds[-_MAX_PENDING_CI_CHECKS:]
    elif len(pending_ci) > _MAX_PENDING_CI_CHECKS:
        pending_ci = pending_ci[-_MAX_PENDING_CI_CHECKS:]
    if len(pending_cmds) < len(pending_ci):
        pending_cmds = [""] * (len(pending_ci) - len(pending_cmds)) + pending_cmds
    elif len(pending_cmds) > len(pending_ci):
        pending_cmds = pending_cmds[-len(pending_ci):] if pending_ci else []
    return pending_ci, pending_cmds


def _sanitize_recent_failures(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        ec = item.get("exit_code")
        if not _is_int_not_bool(ec) or ec == 0:
            continue
        cmd = _normalize_command_text(str(item.get("cmd") or "")) or "<command>"
        out.append({"cmd": cmd, "exit_code": ec})
    if len(out) > _MAX_RECENT_FAILURES:
        del out[:-_MAX_RECENT_FAILURES]
    return out


def _sanitize_touched_files(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str):
            _record_touched_file(out, item)
    return out


def _sanitize_state_fields(data: dict[str, Any], conv_id: str, transcript_path: str) -> dict[str, Any]:
    merged = _default_state(conv_id, transcript_path)
    merged.update(data)
    for num_key in (
        "last_offset",
        "checkpoint_count",
        "rotation_triggered_at_count",
        "compactions",
        "steps",
        "ops_steps",
        "strategy_steps",
        "ci_commands_seen",
        "ci_failed_count",
    ):
        merged[num_key] = _sanitize_nonneg_int(merged.get(num_key), 0)
    merged["checkpoint_ids"] = _dedupe_strs(merged.get("checkpoint_ids"))
    merged["injected_checkpoint_ids"] = _dedupe_strs(merged.get("injected_checkpoint_ids"))
    for bool_key in ("ci_caught", "ci_failed", "ci_passed"):
        val = merged.get(bool_key)
        merged[bool_key] = val if isinstance(val, bool) else None
    pending_ci = [bool(x) for x in merged["pending_ci_checks"]] if isinstance(merged.get("pending_ci_checks"), list) else []
    pending_cmds = (
        [_normalize_command_text(x) if isinstance(x, str) else "" for x in merged["pending_commands"]]
        if isinstance(merged.get("pending_commands"), list)
        else []
    )
    pending_ci, pending_cmds = _align_pending_queues(pending_ci, pending_cmds)
    merged["pending_ci_checks"] = pending_ci
    merged["pending_commands"] = pending_cmds
    merged["touched_files"] = _sanitize_touched_files(merged.get("touched_files"))
    merged["recent_failures"] = _sanitize_recent_failures(merged.get("recent_failures"))
    return merged


def _load_state(paths: list[Path], conv_id: str, transcript_path: str) -> dict[str, Any]:
    norm_req_tr = _norm_fs_path(transcript_path)
    best_key: tuple[int, int, int, int] | None = None
    best_state: dict[str, Any] | None = None
    for idx, path in enumerate(paths):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                continue
            if data.get("conversation_id") != conv_id:
                continue
            raw_cand_tr = data.get("transcript_path")
            norm_cand_tr = _norm_fs_path(raw_cand_tr) if isinstance(raw_cand_tr, str) else ""
            if norm_req_tr and norm_cand_tr and norm_cand_tr != norm_req_tr:
                continue
            sanitized = _sanitize_state_fields(data, conv_id, transcript_path)
            key = (
                sanitized["last_offset"],
                len(sanitized["checkpoint_ids"]),
                sanitized["steps"],
                -idx,
            )
            if best_key is None or key > best_key:
                best_key = key
                best_state = sanitized
        except (OSError, json.JSONDecodeError, ValueError, KeyError, TypeError, AttributeError) as exc:
            _warn_degraded("load_state", exc)
            continue
    return best_state if best_state is not None else _default_state(conv_id, transcript_path)


@contextlib.contextmanager
def _state_rmw_lock(state_paths: list[Path], conv_id: str, timeout_s: float = 0.5) -> Iterator[None]:
    """Best-effort cross-process advisory lock for state RMW serialization."""
    _ = state_paths
    lock_path = Path(tempfile.gettempdir()) / f"fractalpus_pcp_lock_{_safe_cid(conv_id)}.lock"
    fd: int | None = None
    locked = False
    deadline = time.monotonic() + max(0.0, timeout_s)
    try:
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.01)
            else:
                import fcntl

                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.01)
        except OSError:
            pass
        yield
    finally:
        if fd is not None:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(obj, indent=2) + "\n")
        last_exc: OSError | None = None
        for attempt in range(_ATOMIC_REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, str(path))
                return
            except OSError as exc:
                is_retryable = isinstance(exc, PermissionError) or (
                    getattr(exc, "winerror", None) in _WIN_SHARING_ERRS
                )
                if not is_retryable:
                    raise
                last_exc = exc
                if attempt + 1 < _ATOMIC_REPLACE_ATTEMPTS:
                    time.sleep(_ATOMIC_REPLACE_BASE_SLEEP * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _save_state(paths: list[Path], state: dict[str, Any]) -> bool:
    state["schema_version"] = SCHEMA_VERSION
    for path in paths:
        try:
            _atomic_write_json(path, state)
            return True
        except OSError:
            continue
    return False


def _is_ops_target_path(raw_path: str) -> bool:
    norm = raw_path.replace("\\", "/").strip()
    if not norm:
        return False
    return bool(_OPS_TARGET_PATH_RE.search(norm))


def _inspect_tool_call(tool_call: dict[str, Any]) -> tuple[str, bool | None, str, list[str]]:
    """Inspect a transcript tool_call into (bucket, is_ci_cmd_or_none, cmd_text, edited_paths).

    Returns `is_ci_cmd` as a bool ONLY for command-execution calls (which yield a
    corresponding `GENERIC` record with `exit_code`); non-command tools return None
    so `pending_ci_checks` and `pending_commands` stay FIFO-aligned with real exit codes.
    """
    raw_name = str(tool_call.get("name") or tool_call.get("tool") or "").strip().lower()
    tool_name = raw_name.rsplit(":", 1)[-1] if ":" in raw_name else raw_name

    raw_args = tool_call.get("args")
    if raw_args is None:
        raw_args = tool_call.get("input")
    if raw_args is None:
        raw_args = tool_call.get("arguments")
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            args = parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            _warn_degraded("inspect_tool_call.args_json", exc)
            args = {}
    elif isinstance(raw_args, dict):
        args = raw_args
    else:
        args = {}

    cmd_text = ""
    for key in _COMMAND_ARG_KEYS:
        if key in args and isinstance(args[key], str):
            candidate = _unwrap_arg_str(args[key]).strip()
            if candidate:
                cmd_text = candidate
                break

    if tool_name in _COMMAND_TOOL_NAMES or cmd_text:
        is_ci_cmd = bool(_CI_CMD_RE.search(cmd_text)) if cmd_text else False
        trimmed_cmd = _normalize_command_text(cmd_text)
        if cmd_text:
            if "org_bus.py" in cmd_text.lower():
                if _ORG_BUS_LAUNCH_RE.search(cmd_text):
                    return "strategy", is_ci_cmd, trimmed_cmd, []
                if _ORG_BUS_OPS_RE.search(cmd_text):
                    return "ops", is_ci_cmd, trimmed_cmd, []
            if _OPS_CMD_RE.search(cmd_text):
                return "ops", is_ci_cmd, trimmed_cmd, []
        return "strategy", is_ci_cmd, trimmed_cmd, []

    if tool_name in _FILE_EDIT_TOOL_NAMES:
        if tool_name == "apply_patch":
            patch_text = ""
            for key in _PATCH_ARG_KEYS:
                if key in args and isinstance(args[key], str):
                    patch_text = _unwrap_arg_str(args[key])
                    if patch_text:
                        break
            targets = _PATCH_TARGET_RE.findall(patch_text)
            if targets and all(_is_ops_target_path(t) for t in targets):
                return "ops", None, "", targets
            return "strategy", None, "", targets
        for key in _PATH_ARG_KEYS:
            if key in args and isinstance(args[key], str):
                target_path = _unwrap_arg_str(args[key])
                if target_path:
                    bucket = "ops" if _is_ops_target_path(target_path) else "strategy"
                    return bucket, None, "", [target_path]
        return "strategy", None, "", []

    return "strategy", None, "", []


def _classify_tool_call(tool_call: dict[str, Any]) -> tuple[str, bool | None]:
    """Classify a transcript tool_call into ('ops'|'strategy', is_ci_cmd_or_none)."""
    bucket, is_ci_cmd, _, _ = _inspect_tool_call(tool_call)
    return bucket, is_ci_cmd


def _scan_telemetry_delta(
    transcript_path: str | Path,
    start_offset: int,
    end_offset: int,
    state: dict[str, Any],
) -> bool:
    """Incrementally scan only completed bytes `[start_offset : end_offset]` for telemetry.

    Returns True when no scan was needed or scanning succeeded, and False on OSError
    (leaving `state` unmodified so callers do not advance `last_offset`).
    """
    if end_offset <= start_offset:
        return True
    effective_start = start_offset
    if (end_offset - start_offset) > _MAX_TELEMETRY_SCAN_BYTES:
        effective_start = end_offset - _MAX_TELEMETRY_SCAN_BYTES
    try:
        with Path(transcript_path).open("rb") as fh:
            fh.seek(effective_start)
            chunk = fh.read(end_offset - effective_start)
    except OSError:
        return False
    if effective_start > start_offset:
        nl_idx = chunk.find(b"\n")
        if nl_idx != -1:
            chunk = chunk[nl_idx + 1 :]
    if not chunk:
        return True

    max_step = _sanitize_nonneg_int(state.get("steps"), 0)
    ops_steps = _sanitize_nonneg_int(state.get("ops_steps"), 0)
    strategy_steps = _sanitize_nonneg_int(state.get("strategy_steps"), 0)
    raw_pending = [bool(x) for x in (state.get("pending_ci_checks") or [])]
    raw_pending_cmds = [
        _normalize_command_text(x) if isinstance(x, str) else ""
        for x in (state.get("pending_commands") or [])
    ]
    pending, pending_cmds = _align_pending_queues(raw_pending, raw_pending_cmds)
    touched_files = _sanitize_touched_files(state.get("touched_files"))
    recent_failures = _sanitize_recent_failures(state.get("recent_failures"))
    ci_commands_seen = _sanitize_nonneg_int(state.get("ci_commands_seen"), 0)
    ci_failed_count = _sanitize_nonneg_int(state.get("ci_failed_count"), 0)
    ci_caught: bool | None = state.get("ci_caught") if isinstance(state.get("ci_caught"), bool) else None
    ci_failed: bool | None = state.get("ci_failed") if isinstance(state.get("ci_failed"), bool) else None
    ci_passed: bool | None = state.get("ci_passed") if isinstance(state.get("ci_passed"), bool) else None

    for raw_line in chunk.splitlines():
        cleaned = raw_line.lstrip(b"\xef\xbb\xbf").strip()
        if not cleaned:
            continue
        try:
            obj = json.loads(cleaned.decode("utf-8", errors="replace"))
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            _warn_degraded("scan_telemetry_delta.line_json", exc)
            continue
        if not isinstance(obj, dict):
            continue

        step_idx = obj.get("step_index")
        if _is_int_not_bool(step_idx) and step_idx > max_step:
            max_step = step_idx

        rec_type = obj.get("type")
        if rec_type == "PLANNER_RESPONSE" and isinstance(obj.get("tool_calls"), list):
            for tc in obj["tool_calls"]:
                if not isinstance(tc, dict):
                    continue
                bucket, is_ci_cmd, cmd_text, edited_paths = _inspect_tool_call(tc)
                if bucket == "ops":
                    ops_steps += 1
                else:
                    strategy_steps += 1
                for path in edited_paths:
                    _record_touched_file(touched_files, path)
                if is_ci_cmd is not None:
                    pending.append(is_ci_cmd)
                    pending_cmds.append(cmd_text)
                    if len(pending) > _MAX_PENDING_CI_CHECKS or len(pending_cmds) > _MAX_PENDING_CI_CHECKS:
                        pending, pending_cmds = _align_pending_queues(pending, pending_cmds)
        elif rec_type == "GENERIC":
            exit_code = obj.get("exit_code")
            if _is_int_not_bool(exit_code) and pending:
                is_ci = pending.pop(0)
                cmd_str = pending_cmds.pop(0) if pending_cmds else ""
                if exit_code != 0:
                    recent_failures.append({
                        "cmd": (cmd_str or "<command>")[:_MAX_FAILURE_CMD_CHARS],
                        "exit_code": exit_code,
                    })
                    if len(recent_failures) > _MAX_RECENT_FAILURES:
                        del recent_failures[:-_MAX_RECENT_FAILURES]
                if is_ci:
                    ci_commands_seen += 1
                    if exit_code != 0:
                        ci_failed_count += 1
                        ci_failed = True
                        ci_caught = True
                        ci_passed = False
                    elif ci_failed is not True:
                        ci_passed = True
                        ci_caught = False
                        ci_failed = False

    state["steps"] = max_step
    state["ops_steps"] = ops_steps
    state["strategy_steps"] = strategy_steps
    state["pending_ci_checks"] = pending
    state["pending_commands"] = pending_cmds
    state["touched_files"] = touched_files
    state["recent_failures"] = recent_failures
    state["ci_commands_seen"] = ci_commands_seen
    state["ci_failed_count"] = ci_failed_count
    state["ci_caught"] = ci_caught
    state["ci_failed"] = ci_failed
    state["ci_passed"] = ci_passed
    return True


def _trim_with_ellipsis(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3].rstrip() + "..."


def _shorten_path_for_trail(path: str, max_len: int) -> str:
    clean = path.replace("`", "'")
    if len(clean) <= max_len or max_len <= 4:
        return clean[:max_len] if max_len > 0 else ""
    parts = clean.split("/")
    base = parts[-1]
    if len(base) + 4 <= max_len:
        return f".../{base}"
    return "..." + clean[-(max_len - 3):]


def _format_touched_files_line(touched: list[str], budget: int) -> str:
    if not touched or budget <= 0:
        return ""
    prefix = f"- **Touched files ({len(touched)}):** "
    if len(prefix) >= budget:
        return ""
    avail = budget - len(prefix)
    # Try keeping all items first; if too wide, drop oldest items with "+N older, ".
    selected: list[str] = []
    for start_idx in range(len(touched)):
        subset = touched[start_idx:]
        note = f"+{start_idx} older, " if start_idx > 0 else ""
        rendered_items = ", ".join(f"`{p.replace(chr(96), chr(39))}`" for p in subset)
        candidate = note + rendered_items
        if len(candidate) <= avail:
            selected = [candidate]
            break
    if selected:
        return prefix + selected[0]
    # Even the single newest path is too long; shorten its prefix cleanly.
    omitted = len(touched) - 1
    note = f"+{omitted} older, " if omitted > 0 else ""
    item_budget = avail - len(note) - 2  # surrounding backticks
    if item_budget <= 4:
        # Drop the "+N older, " note if necessary to preserve the newest filename.
        note = ""
        item_budget = avail - 2
    if item_budget <= 0:
        return _trim_with_ellipsis(prefix.rstrip(), budget)
    short_last = _shorten_path_for_trail(touched[-1], item_budget)
    return prefix + note + f"`{short_last}`"


def _format_recent_failures_block(failures: list[dict[str, Any]], budget: int) -> str:
    if not failures or budget <= 0:
        return ""
    header = f"- **Recent failures ({len(failures)}):**"
    if len(header) >= budget:
        return ""
    # Prefer keeping the newest failure records when budget is tight.
    rem = budget - len(header)
    kept_rev: list[str] = []
    for item in reversed(failures):
        ec = item["exit_code"]
        cmd = str(item["cmd"]).replace("`", "'")
        line_prefix = f"  - `rc={ec}` `"
        line_suffix = "`"
        overhead = 1 + len(line_prefix) + len(line_suffix)  # leading newline
        if overhead >= rem:
            if not kept_rev:
                cmd_budget = rem - overhead
                if cmd_budget > 0:
                    kept_rev.append(line_prefix + _trim_with_ellipsis(cmd, cmd_budget) + line_suffix)
            break
        full_line = line_prefix + cmd + line_suffix
        if 1 + len(full_line) <= rem:
            kept_rev.append(full_line)
            rem -= 1 + len(full_line)
        else:
            cmd_budget = rem - overhead
            if not kept_rev:
                # Guarantee at least the newest failure shows with truncated command.
                kept_rev.append(line_prefix + _trim_with_ellipsis(cmd, cmd_budget) + line_suffix)
                rem = 0
            elif cmd_budget >= 24:
                kept_rev.append(line_prefix + _trim_with_ellipsis(cmd, cmd_budget) + line_suffix)
                rem = 0
            break
    if not kept_rev:
        return ""
    kept_rev.reverse()
    return "\n".join([header, *kept_rev])


def _parse_portfolio_fetched_epoch(data: dict[str, Any]) -> float | None:
    """Parse `fetched_at_epoch` or ISO-8601 `fetched_at` (with Z or offset) into UTC epoch seconds."""
    raw_epoch = data.get("fetched_at_epoch")
    if isinstance(raw_epoch, (int, float)) and not isinstance(raw_epoch, bool):
        return float(raw_epoch)
    raw_iso = data.get("fetched_at")
    if isinstance(raw_iso, str) and raw_iso.strip():
        iso = raw_iso.strip()
        if iso.endswith("Z"):
            iso = iso[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _extract_mega_epic_maturity(item: dict[str, Any], labels: list[str]) -> str:
    """Extract maturity from explicit field or `maturity:*` label, defaulting to `PROPOSED`."""
    explicit = item.get("maturity")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().upper()
    for lbl in labels:
        if lbl.lower().startswith("maturity:"):
            val = lbl.split(":", 1)[1].strip()
            if val:
                return val.upper()
    return "PROPOSED"


def format_strategic_portfolio_anchor(
    repo_root: Path,
    *,
    max_chars: int = _MAX_PORTFOLIO_ANCHOR_CHARS,
) -> str:
    """Render a compact `[STRATEGIC PORTFOLIO ANCHOR]` block from `.ops/mega_epics_cache.json`.

    - Missing cache file -> returns `""` (silent no-op).
    - Corrupt/malformed JSON or invalid structure -> fail-open compact warning note.
    - Valid cache -> lists open Mega-Epics with number, concise title, maturity, and starvation/stale flags.
    - Strictly enforces `<= max_chars`.
    """
    if max_chars <= 0:
        return ""
    cache_path = Path(repo_root) / ".ops" / "mega_epics_cache.json"
    if not cache_path.exists():
        return ""

    heading = "[STRATEGIC PORTFOLIO ANCHOR]"
    try:
        env = _get_hook_envelope()
        if env is not None and callable(getattr(env, "read_json_file", None)):
            data = env.read_json_file(cache_path, default=None)
            if data is None:
                raw = cache_path.read_text(encoding="utf-8-sig")
                data = json.loads(raw)
        else:
            raw = cache_path.read_text(encoding="utf-8-sig")
            data = json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError, TypeError, KeyError) as exc:
        _warn_degraded("portfolio_cache.read", exc)
        msg = f"{heading}\n- Warning: `.ops/mega_epics_cache.json` is corrupt/unreadable."
        return _trim_with_ellipsis(msg, max_chars) if len(msg) > max_chars else msg

    if not isinstance(data, dict) or not isinstance(data.get("mega_epics"), list):
        msg = f"{heading}\n- Warning: `.ops/mega_epics_cache.json` has invalid structure."
        return _trim_with_ellipsis(msg, max_chars) if len(msg) > max_chars else msg

    cache_repo = data.get("repo")
    if isinstance(cache_repo, str) and cache_repo.strip():
        try:
            config_loader = _load_script_module("config_loader")
            configured_repo = config_loader.resolve_github_repo(cfg=config_loader.load_config(repo_root))
        except (FileNotFoundError, ImportError):
            configured_repo = ""
        except Exception as exc:
            _warn_degraded("portfolio_cache.config_loader", exc)
            configured_repo = ""
        if configured_repo and cache_repo.strip().lower() != configured_repo.strip().lower():
            return ""

    fetched_epoch = _parse_portfolio_fetched_epoch(data)
    is_stale = (
        fetched_epoch is not None
        and (time.time() - fetched_epoch) > _PORTFOLIO_CACHE_STALE_SEC
    )

    mega_epics = [item for item in data["mega_epics"] if isinstance(item, dict)]
    if not mega_epics:
        return ""

    lines: list[str] = [heading]
    if is_stale:
        lines.append("- Flag: PORTFOLIO_CACHE_STALE")

    for item in mega_epics:
        num = item.get("number")
        title_raw = str(item.get("title") or "").strip().replace("\n", " ")
        title = _trim_with_ellipsis(title_raw, 60) if len(title_raw) > 60 else (title_raw or "(untitled)")
        raw_labels = item.get("labels")
        labels: list[str] = []
        if isinstance(raw_labels, list):
            for lbl in raw_labels:
                if isinstance(lbl, str):
                    cleaned = lbl.strip()
                    if cleaned:
                        labels.append(cleaned)
                elif isinstance(lbl, dict):
                    name = lbl.get("name")
                    if isinstance(name, str) and name.strip():
                        labels.append(name.strip())
        maturity = _extract_mega_epic_maturity(item, labels)

        active_children = item.get("active_children")
        starved = (
            (isinstance(active_children, int) and not isinstance(active_children, bool) and active_children == 0)
            or any(lbl.lower() == "status:starved" for lbl in labels)
        )

        num_part = f"#{num}" if num is not None else "#?"
        flags: list[str] = []
        if starved:
            flags.append("[STARVATION ALARM]")
        flag_suffix = f" {' '.join(flags)}" if flags else ""
        candidate = f"- {num_part} {title} ({maturity}){flag_suffix}"

        tentative = "\n".join([*lines, candidate])
        if len(tentative) <= max_chars:
            lines.append(candidate)
        else:
            break

    block = "\n".join(lines)
    if len(block) > max_chars:
        return _trim_with_ellipsis(block, max_chars)
    return block


def format_compaction_trail(state: dict[str, Any], max_chars: int = _MAX_COMPACTION_TRAIL_CHARS) -> str:
    """Render a deterministic bounded markdown anchor trail (`< 800` chars).

    Returns empty string when neither `touched_files` nor `recent_failures` is non-empty.
    """
    touched = _sanitize_touched_files(state.get("touched_files"))
    failures = _sanitize_recent_failures(state.get("recent_failures"))
    if not touched and not failures:
        return ""
    heading = "## Anchored Compaction Trail"
    if max_chars <= len(heading):
        return _trim_with_ellipsis(heading, max_chars)

    body_budget = max_chars - len(heading) - 1  # single newline after heading
    if touched and failures:
        # Allocate budget proportionally while reserving room for both sections.
        raw_fail_est = len(_format_recent_failures_block(failures, body_budget))
        raw_touch_est = len(_format_touched_files_line(touched, body_budget))
        if raw_fail_est + 1 + raw_touch_est <= body_budget:
            touch_budget = raw_touch_est
            fail_budget = raw_fail_est
        else:
            fail_budget = min(raw_fail_est, max(120, (body_budget - 1) * 55 // 100))
            touch_budget = body_budget - 1 - fail_budget
            if raw_touch_est < touch_budget:
                fail_budget = body_budget - 1 - raw_touch_est
                touch_budget = raw_touch_est
        touch_block = _format_touched_files_line(touched, touch_budget)
        fail_block = _format_recent_failures_block(failures, fail_budget)
        parts = [heading]
        if touch_block:
            parts.append(touch_block)
        if fail_block:
            parts.append(fail_block)
        block = "\n".join(parts)
    elif touched:
        touch_block = _format_touched_files_line(touched, body_budget)
        block = f"{heading}\n{touch_block}" if touch_block else heading
    else:
        fail_block = _format_recent_failures_block(failures, body_budget)
        block = f"{heading}\n{fail_block}" if fail_block else heading

    if len(block) > max_chars:
        return _trim_with_ellipsis(block, max_chars)
    return block


def _append_compaction_trail(base_text: str, trail: str, max_chars: int) -> str:
    """Append `trail` to `base_text` while strictly honoring `max_chars`."""
    if max_chars <= 0:
        return ""

    # Detect shift rotation trigger marker with strict priority order.
    trigger_idx = -1
    trigger_sep_len = 0
    for marker, sep_len in (
        ("\n\n## [SHIFT_ROTATION_TRIGGER]", 2),
        ("## [SHIFT_ROTATION_TRIGGER]", 0),
        ("[SHIFT_ROTATION_TRIGGER]", 0),
    ):
        found = base_text.find(marker)
        if found != -1:
            trigger_idx = found
            trigger_sep_len = sep_len
            break

    if trigger_idx != -1:
        if trigger_sep_len > 0:
            head = base_text[:trigger_idx]
            trigger_footer = base_text[trigger_idx + trigger_sep_len :]
        else:
            line_start = base_text.rfind("\n", 0, trigger_idx)
            if line_start != -1:
                head = base_text[:line_start].rstrip("\r\n")
                trigger_footer = base_text[line_start + 1 :]
            else:
                head = base_text[:trigger_idx].rstrip("\r\n")
                trigger_footer = base_text[trigger_idx:]

        if not trail:
            if len(base_text) <= max_chars:
                return base_text
            if len(trigger_footer) >= max_chars:
                return trigger_footer[:max_chars]
            head_budget = max_chars - len(trigger_footer) - 2
            if head and head_budget > 0:
                return f"{_trim_with_ellipsis(head, head_budget)}\n\n{trigger_footer}"[:max_chars]
            return trigger_footer[:max_chars]

        combined = f"{base_text}\n\n{trail}" if base_text else trail
        if len(combined) <= max_chars:
            return combined

        if len(trigger_footer) >= max_chars:
            return trigger_footer[:max_chars]

        rem_after_footer = max_chars - len(trigger_footer)
        if rem_after_footer <= 2:
            return trigger_footer[:max_chars]

        if len(trail) + 2 <= rem_after_footer:
            head_budget = rem_after_footer - len(trail) - 4
            if head and head_budget > 0:
                result = f"{_trim_with_ellipsis(head, head_budget)}\n\n{trigger_footer}\n\n{trail}"
            else:
                result = f"{trigger_footer}\n\n{trail}"
        else:
            trail_budget = rem_after_footer - 2
            if trail_budget > 0:
                result = f"{trigger_footer}\n\n{_trim_with_ellipsis(trail, trail_budget)}"
            else:
                result = trigger_footer[:max_chars]

        return result[:max_chars] if len(result) > max_chars else result

    if not trail:
        return base_text[:max_chars] if len(base_text) > max_chars else base_text
    if len(trail) >= max_chars:
        return _trim_with_ellipsis(trail, max_chars)
    combined = f"{base_text}\n\n{trail}" if base_text else trail
    if len(combined) <= max_chars:
        return combined

    budget_for_base = max_chars - len(trail) - 2
    if budget_for_base <= 0:
        return _trim_with_ellipsis(trail, max_chars)

    # Preserve priority shift pins tail intact when trimming base_text.
    pins_marker = "## Dynamic Mid-Shift Pins (Highest-Priority Breadcrumbs)"
    pins_idx = base_text.find(f"\n\n{pins_marker}")
    pins_sep_len = 2
    if pins_idx == -1:
        pins_idx = base_text.find(pins_marker)
        pins_sep_len = 0
    if pins_idx != -1:
        body_part = base_text[:pins_idx].rstrip()
        pins_tail = base_text[pins_idx + pins_sep_len :]
        if len(pins_tail) < budget_for_base:
            body_budget = budget_for_base - len(pins_tail) - 2
            if body_part and body_budget > 0:
                trimmed_base = f"{_trim_with_ellipsis(body_part, body_budget)}\n\n{pins_tail}"
            else:
                trimmed_base = pins_tail
        else:
            trimmed_base = pins_tail[:budget_for_base]
        result = f"{trimmed_base}\n\n{trail}"
    else:
        result = f"{_trim_with_ellipsis(base_text, budget_for_base)}\n\n{trail}"
    if len(result) > max_chars:
        return result[:max_chars]
    return result


def build_telemetry_snapshot(state: dict[str, Any], conversation_id: str = "") -> dict[str, Any]:
    """Build an anti-monkey-paw telemetry snapshot compatible with `rsi_metrics.py`.

    - Always includes `compactions` (int) and `steps` (int).
    - Includes `ops_steps` / `strategy_steps` ONLY when `ops_steps + strategy_steps > 0`.
    - Includes `ci_caught`, `ci_failed`, `ci_passed` ONLY when explicitly bool (never fake False).
    """
    snapshot: dict[str, Any] = {
        "compactions": _sanitize_nonneg_int(state.get("compactions"), 0),
        "steps": _sanitize_nonneg_int(state.get("steps"), 0),
    }
    cid = str(conversation_id or state.get("conversation_id") or "").strip()
    if cid:
        snapshot["conversation_id"] = cid
    ops_steps = _sanitize_nonneg_int(state.get("ops_steps"), 0)
    strategy_steps = _sanitize_nonneg_int(state.get("strategy_steps"), 0)
    if ops_steps + strategy_steps > 0:
        snapshot["ops_steps"] = ops_steps
        snapshot["strategy_steps"] = strategy_steps
    for key in ("ci_caught", "ci_failed", "ci_passed"):
        val = state.get(key)
        if isinstance(val, bool):
            snapshot[key] = val
    return snapshot


def _write_telemetry_sidecar(card: dict[str, Any], conv_id: str, snapshot: dict[str, Any]) -> bool | None:
    """Atomically write per-conversation telemetry sidecar next to `done_sentinel`.

    Returns:
      - `None` if `done_sentinel` is empty (no sidecar configured)
      - `True` if sidecar was written successfully
      - `False` if parent dir is missing or write failed with `OSError`

    Never creates or modifies `DONE.json`, `SHIFT_HANDOFF.json`, shared `registry.json`,
    or missing parent directories. Any OSError is swallowed so PCP recovery never breaks.
    """
    done_sentinel = str(card.get("done_sentinel") or "").strip()
    if not done_sentinel:
        return None
    try:
        parent = Path(done_sentinel).parent
        if not parent.is_dir():
            return False
        sidecar_path = parent / f"manifest_telemetry_{_safe_cid(conv_id)}.json"
        conv_entry = dict(snapshot)
        conv_entry["conversation_id"] = conv_id or "default"
        _atomic_write_json(
            sidecar_path,
            {
                "schema_version": "1.0",
                "conversations": [conv_entry],
            },
        )
        return True
    except OSError:
        return False


def _resolve_shift_card_with_worktree_fallback(
    conv_id: str,
    art_path: Path | None,
    cwd: str | None,
    ws_paths: list[str] | None,
) -> tuple[dict[str, Any], str, Path | None]:
    """Resolve shift card, falling back to primary repo root when linked worktree lacks sentinel."""
    pe = _get_pcp_engine()
    card, card_source, card_path = pe.resolve_shift_card(
        conversation_id=conv_id,
        artifact_dir=art_path,
        cwd=cwd,
        workspace_paths=ws_paths,
    )
    if str(card.get("done_sentinel") or "").strip():
        return card, card_source, card_path

    ws_root = pe.resolve_workspace_root(cwd, ws_paths)
    primary_ws = pe.resolve_primary_repo_root(ws_root)
    if primary_ws is None or (ws_root is not None and _norm_fs_path(str(primary_ws)) == _norm_fs_path(str(ws_root))):
        return card, card_source, card_path

    retry_card, retry_source, retry_path = pe.resolve_shift_card(
        conversation_id=conv_id,
        artifact_dir=art_path,
        cwd=str(primary_ws),
        workspace_paths=None,
    )
    if str(retry_card.get("done_sentinel") or "").strip() or (
        retry_source
        and retry_source not in ("interactive", "default", "none")
        and card_source in ("", "interactive", "default", "none")
    ):
        return retry_card, retry_source, retry_path
    return card, card_source, card_path


def _noop_commit() -> None:
    return None


def _collect_bus_inbox(payload: dict[str, Any]) -> tuple[str, Callable[[], None]]:
    """Read .ops/bus_inbox/<cid>_*.json messages and return (text, deferred_commit_fn)."""
    conv_id = _extract_conv_id(payload)
    if not conv_id:
        return "", _noop_commit
    pe = _get_pcp_engine()
    ws = pe.resolve_workspace_root(payload.get("cwd"), payload.get("workspacePaths"))
    if ws is None:
        return "", _noop_commit
    inbox_dir = ws / ".ops" / "bus_inbox"
    if not inbox_dir.is_dir():
        return "", _noop_commit
    safe_cid = _safe_cid(conv_id)
    inbox_entries: list[str] = []
    pending_writes: list[tuple[Path, dict[str, Any]]] = []
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lock_path = inbox_dir / f".{safe_cid}.lock"
    lock_fd: int | None = None
    deadline = time.monotonic() + _INBOX_LOCK_TIMEOUT_S
    while True:
        try:
            lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > 10.0:
                    lock_path.unlink()
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        except OSError:
            break
    try:
        msg_files = sorted(inbox_dir.glob(f"{_glob.escape(safe_cid)}_*.json"))
        loaded_msgs: list[tuple[Path, dict[str, Any]]] = []
        superseded_ids: set[str] = set()
        already_handled_keys: set[str] = set()
        for msg_path in msg_files:
            try:
                msg_data = json.loads(msg_path.read_text(encoding="utf-8-sig", errors="replace"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(msg_data, dict):
                continue
            loaded_msgs.append((msg_path, msg_data))
            sup_id = str(msg_data.get("supersedes_id") or "").strip()
            if sup_id:
                superseded_ids.add(sup_id)
            st = str(msg_data.get("status") or "").strip().lower()
            if st in ("delivered", "acknowledged"):
                dedup_key = str(msg_data.get("idempotency_key") or msg_data.get("message_id") or msg_data.get("id") or "").strip()
                if dedup_key:
                    already_handled_keys.add(dedup_key)

        seen_keys: set[str] = set(already_handled_keys)
        for msg_path, msg_data in loaded_msgs:
            st = str(msg_data.get("status") or "").strip().lower()
            if st not in ("queued", "unread", "notified"):
                continue
            msg_id = str(msg_data.get("message_id") or msg_data.get("id") or msg_path.stem).strip()
            if msg_id in superseded_ids:
                continue
            dedup_key = str(msg_data.get("idempotency_key") or msg_id).strip()
            if dedup_key and dedup_key in seen_keys:
                continue
            if dedup_key:
                seen_keys.add(dedup_key)

            sender = str(msg_data.get("from") or msg_data.get("sender") or "bus").strip()
            subj = str(msg_data.get("subject") or msg_data.get("kind") or msg_path.name).strip()
            ts = str(msg_data.get("timestamp") or msg_data.get("created_utc") or "").strip()
            sup_id = str(msg_data.get("supersedes_id") or "").strip()
            body_text = str(msg_data.get("body") or msg_data.get("message") or "").strip()

            meta_parts = [f"id={msg_id}", f"from={sender}"]
            if ts:
                meta_parts.append(f"ts={ts}")
            if sup_id:
                meta_parts.append(f"supersedes={sup_id}")
            header_line = f"- [{ ' | '.join(meta_parts) }] {subj}"

            if len(body_text) <= 4000:
                entry = f"- [{sender}] {subj}: {body_text}" if body_text else f"- [{sender}] {subj}"
                msg_data["status"] = "delivered"
                msg_data["delivered_utc"] = now_utc
            else:
                preview = body_text[:400].replace("\n", " ").rstrip()
                entry = (
                    f"{header_line}\n"
                    f"  [TRUNCATED: {len(body_text)} chars > 4000] Preview: {preview}...\n"
                    f"  File: {msg_path}\n"
                    f"  Full read & ack: fractalpus bus inbox --cid {conv_id} --full --ack"
                )
                msg_data["status"] = "notified"
                msg_data["notified_utc"] = now_utc

            msg_data["delivery_attempts"] = int(msg_data.get("delivery_attempts") or 0) + 1
            msg_data["last_surfaced_utc"] = now_utc
            msg_data["last_surfaced_by"] = "pcp_recovery_hook"
            inbox_entries.append(entry)
            pending_writes.append((msg_path, msg_data))
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass
            try:
                lock_path.unlink()
            except OSError:
                pass

    if not inbox_entries:
        return "", _noop_commit

    def _commit() -> None:
        for msg_path, msg_data in pending_writes:
            try:
                _atomic_write_json(msg_path, msg_data)
            except OSError:
                pass

    return "[DURABLE BUS INBOX]\n" + "\n".join(inbox_entries), _commit


def _consume_bus_inbox(payload: dict[str, Any]) -> str:
    """Backwards-compatible wrapper that collects and immediately commits durable bus inbox updates."""
    msg, commit_fn = _collect_bus_inbox(payload)
    commit_fn()
    return msg


_ACTIVE_WATCH_STATUSES = ("active", "pending", "armed", "")
_LEGACY_WATCH_TTL_S = 1800.0


def _is_pid_alive(pid: Any) -> bool:
    """Cross-platform pure-stdlib check for whether a numeric PID is alive."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                return bool(ok and exit_code.value == STILL_ACTIVE)
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, OverflowError, ValueError):
            return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _parse_watch_iso_utc_ts(raw: Any) -> float | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def _is_watch_entry_live(
    w: dict[str, Any],
    *,
    now_ts: float | None = None,
    legacy_ttl_s: float = _LEGACY_WATCH_TTL_S,
) -> bool:
    w_status = str(w.get("status") if w.get("status") is not None else "active").strip().lower()
    if w_status not in _ACTIVE_WATCH_STATUSES:
        return False
    if "pid" in w:
        return _is_pid_alive(w.get("pid"))
    ref_now = time.time() if now_ts is None else float(now_ts)
    ts = _parse_watch_iso_utc_ts(w.get("updated_utc") or w.get("created_utc"))
    if ts is not None and (ref_now - ts) > legacy_ttl_s:
        return False
    return True


def _should_prune_watch_entry(
    w: Any,
    *,
    now_ts: float,
    legacy_ttl_s: float = _LEGACY_WATCH_TTL_S,
) -> bool:
    if not isinstance(w, dict):
        return False
    w_status = str(w.get("status") if w.get("status") is not None else "active").strip().lower()
    if w_status not in _ACTIVE_WATCH_STATUSES:
        return False
    return not _is_watch_entry_live(w, now_ts=now_ts, legacy_ttl_s=legacy_ttl_s)


def _prune_stale_bus_watches_obj(
    raw_watches: Any,
    *,
    now_ts: float | None = None,
    legacy_ttl_s: float = _LEGACY_WATCH_TTL_S,
) -> tuple[Any, bool]:
    ref_now = time.time() if now_ts is None else float(now_ts)
    if isinstance(raw_watches, list):
        filtered = [w for w in raw_watches if not _should_prune_watch_entry(w, now_ts=ref_now, legacy_ttl_s=legacy_ttl_s)]
        return filtered, len(filtered) != len(raw_watches)
    if isinstance(raw_watches, dict):
        if "watches" in raw_watches:
            inner = raw_watches.get("watches")
            if isinstance(inner, dict):
                filtered_d = {
                    k: v
                    for k, v in inner.items()
                    if not _should_prune_watch_entry(v, now_ts=ref_now, legacy_ttl_s=legacy_ttl_s)
                }
                if len(filtered_d) != len(inner):
                    updated = dict(raw_watches)
                    updated["watches"] = filtered_d
                    return updated, True
            elif isinstance(inner, list):
                filtered_l = [
                    w for w in inner if not _should_prune_watch_entry(w, now_ts=ref_now, legacy_ttl_s=legacy_ttl_s)
                ]
                if len(filtered_l) != len(inner):
                    updated = dict(raw_watches)
                    updated["watches"] = filtered_l
                    return updated, True
        else:
            filtered_d = {
                k: v
                for k, v in raw_watches.items()
                if not _should_prune_watch_entry(v, now_ts=ref_now, legacy_ttl_s=legacy_ttl_s)
            }
            if len(filtered_d) != len(raw_watches):
                return filtered_d, True
    return raw_watches, False


def _check_bus_watches(payload: dict[str, Any]) -> str:
    """Best-effort fast watch recovery check on .ops/bus_watches.json (§5)."""
    pe = _get_pcp_engine()
    resolve_fn = getattr(pe, "resolve_workspace_root", None)
    if callable(resolve_fn):
        ws = resolve_fn(payload.get("cwd"), payload.get("workspacePaths"))
    else:
        cwd_val = payload.get("cwd")
        ws = Path(str(cwd_val)).resolve() if cwd_val else None
    if ws is None:
        return ""
    watches_path = ws / ".ops" / "bus_watches.json"
    if not watches_path.is_file():
        return ""
    try:
        current_mtime = watches_path.stat().st_mtime
    except OSError:
        return ""
    now_ts = time.time()
    marker_path = Path(tempfile.gettempdir()) / f"fractalpus_watch_restore_{_safe_cid(ws.name)}.json"
    skip_restore = False
    if marker_path.is_file():
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8-sig"))
            if isinstance(marker, dict):
                last_checked = float(marker.get("checked_at") or 0.0)
                last_mtime = float(marker.get("mtime") or -1.0)
                if (now_ts - last_checked) < _WATCH_RESTORE_COOLDOWN_S and last_mtime == current_mtime:
                    skip_restore = True
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            _warn_degraded("bus_watches.marker_read", exc)
    if not skip_restore:
        try:
            obs_mod = _load_script_module("org_bus_supervisor")
            restore_fn = getattr(obs_mod, "restore_persisted_watches", None)
            if callable(restore_fn):
                try:
                    res = restore_fn(watches_path=watches_path, repo_root=ws)
                except TypeError:
                    res = restore_fn(ws)
                _ = isinstance(res, (dict, list))
            _atomic_write_json(marker_path, {"checked_at": now_ts, "mtime": current_mtime})
        except (FileNotFoundError, ImportError):
            pass
        except Exception as exc:  # noqa: BLE001
            _warn_degraded("bus_watches.restore", exc)
    try:
        raw_watches = json.loads(watches_path.read_text(encoding="utf-8-sig", errors="replace"))
        pruned_watches, did_prune = _prune_stale_bus_watches_obj(raw_watches, now_ts=now_ts)
        if did_prune:
            try:
                _atomic_write_json(watches_path, pruned_watches)
            except OSError as exc:
                _warn_degraded("bus_watches.prune_write", exc)
            raw_watches = pruned_watches
        watch_items: list[tuple[str, dict[str, Any]]] = []
        if isinstance(raw_watches, dict):
            inner = raw_watches.get("watches")
            if isinstance(inner, dict):
                for key, val in inner.items():
                    if isinstance(val, dict):
                        watch_items.append((str(key), val))
            elif isinstance(inner, list):
                for val in inner:
                    if isinstance(val, dict):
                        watch_items.append(("", val))
        elif isinstance(raw_watches, list):
            for val in raw_watches:
                if isinstance(val, dict):
                    watch_items.append(("", val))
        rearm_lines: list[str] = []
        _ap_cmd = "fractalpus autopilot start --background --subsystems heartbeat,release_train,ci_triage"
        for fallback_id, w in watch_items:
            if not _is_watch_entry_live(w, now_ts=now_ts):
                continue
            w_cid = str(w.get("conversation_id") or w.get("cid") or "").strip()
            w_id = str(w.get("id") or w.get("watch_id") or fallback_id).strip()
            if w_cid:
                rearm_lines.append(
                    f"- [Rev 43 Comms v2] Child {w_cid} pushes via `send_message`/`fractalpus bus send`; run `{_ap_cmd}`."
                )
            elif w_id:
                rearm_lines.append(
                    f"- [Rev 43 Comms v2] Watch {w_id} superseded by push-first Comms v2; run `{_ap_cmd}`."
                )
            else:
                rearm_lines.append(
                    f"- [Rev 43 Comms v2] Push-first `send_message`/`fractalpus bus send` (no polling); run `{_ap_cmd}`."
                )
        if rearm_lines:
            return "[ACTIVE BUS WATCHES]\n" + "\n".join(rearm_lines)
    except Exception as exc:  # noqa: BLE001
        _warn_degraded("bus_watches.check", exc)
    return ""


def _append_extra_within_budget(base_text: str, extra_msg: str, max_chars: int) -> str:
    """Append extra_msg (inbox + watches) to base_text while respecting max_chars."""
    if not extra_msg:
        return base_text[:max_chars] if max_chars > 0 and len(base_text) > max_chars else base_text
    if max_chars <= 0:
        return ""
    if not base_text:
        return extra_msg[:max_chars] if len(extra_msg) > max_chars else extra_msg
    combined = f"{base_text}\n\n{extra_msg}"
    if len(combined) <= max_chars:
        return combined
    # Preserve SHIFT_ROTATION_TRIGGER if present in base_text, plus extra_msg.
    return _append_compaction_trail(base_text, extra_msg, max_chars)


def handle_pre_invocation_with_commit(payload: dict[str, Any]) -> tuple[dict[str, Any], Callable[[], None]]:
    if not isinstance(payload, dict):
        return {}, _noop_commit
    inbox_msg, commit_inbox = _collect_bus_inbox(payload)
    watches_msg = _check_bus_watches(payload)
    extra_parts = [p for p in (inbox_msg, watches_msg) if p]
    extra_msg = "\n\n".join(extra_parts)
    res = _handle_pre_invocation_pcp(payload)
    if not extra_msg:
        return res, _noop_commit
    pe = _get_pcp_engine()
    max_pcp_chars = int(getattr(pe, "MAX_PCP_CHARS", 8192))
    if not res:
        msg = _append_extra_within_budget("", extra_msg, max_pcp_chars)
        return _format_system_message(payload, msg), commit_inbox
    steps = res.get("injectSteps")
    if isinstance(steps, list) and steps and isinstance(steps[0], dict):
        sm = steps[0].get("systemMessage")
        if isinstance(sm, dict) and isinstance(sm.get("systemMessage"), str):
            sm["systemMessage"] = _append_extra_within_budget(sm["systemMessage"], extra_msg, max_pcp_chars)
            return res, commit_inbox
    hso = res.get("hookSpecificOutput")
    if isinstance(hso, dict) and isinstance(hso.get("additionalContext"), str):
        merged = _append_extra_within_budget(hso["additionalContext"], extra_msg, max_pcp_chars)
        hso["additionalContext"] = merged
        res["systemMessage"] = merged
        return res, commit_inbox
    return res, commit_inbox


def handle_pre_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    res, commit_fn = handle_pre_invocation_with_commit(payload)
    commit_fn()
    return res


def _build_and_record_capability_hints(
    ws_root: Path | None,
    conv_id: str,
    newest_id: str,
    task_context: str,
    state: dict[str, Any],
) -> str:
    if ws_root is None:
        return ""
    try:
        try:
            from fractalpus import capability_discovery as _cap_disc
        except ImportError:
            return ""

        build_fn = getattr(_cap_disc, "build_action_time_capability_index", None)
        if not callable(build_fn):
            return ""
        try:
            index = build_fn(ws_root, task_context=task_context)
        except TypeError:
            index = build_fn(ws_root)
        if not isinstance(index, dict):
            return ""

        record_fn = getattr(_cap_disc, "record_capability_event", None)
        if callable(record_fn):
            exec_id = f"pcp:{conv_id}:{newest_id}"
            recorded = _dedupe_strs(state.get("recorded_capability_execution_ids"))
            if exec_id not in recorded:
                try:
                    record_fn(
                        ws_root,
                        stage="discovered",
                        capability_id="pcp.capability_hints",
                        execution_id=exec_id,
                        provenance={
                            "source": "pcp_recovery_hook",
                            "conversation_id": conv_id,
                            "checkpoint_id": newest_id,
                        },
                    )
                except Exception as exc:
                    _warn_degraded("capability_hints.record", exc)
                recorded.append(exec_id)
                state["recorded_capability_execution_ids"] = recorded[-32:]

        packet_fn = getattr(_cap_disc, "build_capability_context_packet", None)
        ctx_packet = index.get("context_packet")
        if isinstance(ctx_packet, dict) and ctx_packet.get("schema") == "CapabilityContextPacket.v1":
            # Honor valid empty packets (zero applicable capabilities -> emit nothing).
            return str(ctx_packet.get("text") or "").strip()[:800]
        if callable(packet_fn):
            try:
                built = packet_fn(
                    ws_root,
                    task_context=task_context,
                    decision_boundary="pcp_recovery",
                    max_chars=800,
                )
                if isinstance(built, dict) and built.get("schema") == "CapabilityContextPacket.v1":
                    return str(built.get("text") or "").strip()[:800]
            except Exception as exc:
                _warn_degraded("capability_hints.packet", exc)

        hints = [
            str(h).strip()
            for h in (index.get("decision_hints") or [])
            if isinstance(h, str) and h.strip() and not h.strip().lower().startswith("degraded ")
        ]
        if not hints:
            return ""
        body = "## Situational Capability Hints\n" + "\n".join(f"- {h}" for h in hints[:4])
        return body[:800]
    except Exception as exc:
        _warn_degraded("capability_hints", exc)
        return ""


HUMAN_PCP_ANCHOR_SCHEMA_VERSION = 1


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _human_pcp_anchor_path(
    *,
    repo_root: Path | None = None,
    conversation_id: str | None = None,
    artifact_dir: Path | None = None,
    scope: str = "conversation",
) -> Path | None:
    """Return the canonical path for a human PCP anchor file."""
    eff_scope = (scope or "conversation").strip().lower()
    if repo_root is not None:
        root = Path(repo_root)
        if eff_scope == "repo":
            return root / ".ops" / "pcp_anchor.json"
        if conversation_id:
            return root / ".ops" / "pcp_anchors" / f"{_safe_cid(conversation_id)}.json"
        return root / ".ops" / "pcp_anchor.json"
    if artifact_dir is not None:
        return Path(artifact_dir) / ".pcp_human_anchor.json"
    return None


def _human_pcp_candidate_paths(
    *,
    repo_root: Path | None = None,
    conversation_id: str | None = None,
    artifact_dir: Path | None = None,
) -> list[tuple[str, Path]]:
    """Return ordered `(scope, path)` candidates: conversation > repo-default > artifact fallback."""
    candidates: list[tuple[str, Path]] = []
    if repo_root is not None:
        root = Path(repo_root)
        if conversation_id:
            candidates.append(("conversation", root / ".ops" / "pcp_anchors" / f"{_safe_cid(conversation_id)}.json"))
        candidates.append(("repo", root / ".ops" / "pcp_anchor.json"))
    elif artifact_dir is not None:
        candidates.append(("conversation", Path(artifact_dir) / ".pcp_human_anchor.json"))
    return candidates


def _read_human_pcp_anchor_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def arm_human_pcp_anchor(
    *,
    repo_root: Path | None = None,
    conversation_id: str | None = None,
    artifact_dir: Path | None = None,
    scope: str = "conversation",
    prompt_ref: str | None = None,
    inline_text: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Arm (create or overwrite) a human post-compaction anchor atomically on disk."""
    eff_scope = (scope or "conversation").strip().lower()
    if eff_scope not in ("conversation", "repo"):
        eff_scope = "conversation"
    if eff_scope == "conversation" and not conversation_id and repo_root is not None:
        eff_scope = "repo"
    target = _human_pcp_anchor_path(
        repo_root=repo_root,
        conversation_id=conversation_id,
        artifact_dir=artifact_dir,
        scope=eff_scope,
    )
    if target is None:
        raise ValueError("Cannot arm human PCP anchor without repo_root or artifact_dir")

    now = _utc_now_iso()
    clean_ref = prompt_ref.strip() if isinstance(prompt_ref, str) and prompt_ref.strip() else None
    clean_inline = inline_text.strip() if isinstance(inline_text, str) and inline_text.strip() else None
    if clean_ref and clean_ref.lower().startswith("@prompt:"):
        clean_ref = clean_ref.split(":", 1)[1].strip() or None

    doc: dict[str, Any] = {
        "schema_version": HUMAN_PCP_ANCHOR_SCHEMA_VERSION,
        "scope": eff_scope,
        "conversation_id": conversation_id if (conversation_id and eff_scope == "conversation") else None,
        "active": True,
        "paused": False,
        "prompt_ref": clean_ref,
        "inline_text": clean_inline,
        "compactions_survived": 0,
        "armed_at": now,
        "updated_at": now,
        "last_injected_at": None,
    }
    _atomic_write_json(target, doc)
    return target, doc


def load_human_pcp_anchor(
    *,
    repo_root: Path | None = None,
    conversation_id: str | None = None,
    artifact_dir: Path | None = None,
    scope: str | None = None,
) -> tuple[Path | None, dict[str, Any] | None]:
    """Load the effective human PCP anchor (conversation > repo-default > artifact fallback)."""
    if scope is not None:
        target = _human_pcp_anchor_path(
            repo_root=repo_root,
            conversation_id=conversation_id,
            artifact_dir=artifact_dir,
            scope=scope,
        )
        if target is None:
            return None, None
        doc = _read_human_pcp_anchor_file(target)
        return (target, doc) if doc is not None else (None, None)

    for _cand_scope, path in _human_pcp_candidate_paths(
        repo_root=repo_root,
        conversation_id=conversation_id,
        artifact_dir=artifact_dir,
    ):
        doc = _read_human_pcp_anchor_file(path)
        if doc is not None:
            return path, doc
    return None, None


def set_human_pcp_paused(
    paused: bool,
    *,
    repo_root: Path | None = None,
    conversation_id: str | None = None,
    artifact_dir: Path | None = None,
    scope: str | None = None,
) -> tuple[Path | None, dict[str, Any] | None]:
    """Pause or resume an existing human PCP anchor atomically."""
    path, doc = load_human_pcp_anchor(
        repo_root=repo_root,
        conversation_id=conversation_id,
        artifact_dir=artifact_dir,
        scope=scope,
    )
    if path is None or doc is None:
        return None, None
    updated = dict(doc)
    updated["paused"] = bool(paused)
    updated["updated_at"] = _utc_now_iso()
    _atomic_write_json(path, updated)
    return path, updated


def clear_human_pcp_anchor(
    *,
    repo_root: Path | None = None,
    conversation_id: str | None = None,
    artifact_dir: Path | None = None,
    scope: str | None = None,
) -> bool:
    """Remove the target (or effective) human PCP anchor file if it exists."""
    if scope is not None:
        target = _human_pcp_anchor_path(
            repo_root=repo_root,
            conversation_id=conversation_id,
            artifact_dir=artifact_dir,
            scope=scope,
        )
        if target is None or not target.is_file():
            return False
        target.unlink(missing_ok=True)
        return True

    path, _doc = load_human_pcp_anchor(
        repo_root=repo_root,
        conversation_id=conversation_id,
        artifact_dir=artifact_dir,
    )
    if path is None or not path.is_file():
        return False
    path.unlink(missing_ok=True)
    return True


def _resolve_prompt_ref_text(prompt_ref: str, repo_root: Path | None = None) -> str:
    """Resolve `@prompt:<Name>` via PV-1 PromptVault if available, else local fallback."""
    name = prompt_ref.strip()
    if name.lower().startswith("@prompt:"):
        name = name.split(":", 1)[1].strip()
    if not name:
        return ""

    # 1. Dynamic PV-1 PromptVault integration (when merged/available)
    try:
        from fractalpus.prompts.vault import PromptVault  # type: ignore[import-not-found]

        try:
            vault = PromptVault(repo_root=repo_root) if repo_root is not None else PromptVault()
        except TypeError:
            vault = PromptVault()
        for meth_name in ("resolve", "get_text", "get", "load"):
            meth = getattr(vault, meth_name, None)
            if not callable(meth):
                continue
            try:
                res = meth(name)
            except (OSError, KeyError, ValueError, TypeError, AttributeError, RuntimeError) as exc:
                _warn_degraded(f"prompt_vault.{meth_name}", exc)
                continue
            if isinstance(res, str) and res.strip():
                return res.strip()
            if isinstance(res, dict):
                for key in ("content", "text", "body", "prompt"):
                    val = res.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
    except ImportError:
        pass
    except (OSError, KeyError, ValueError, TypeError, AttributeError, RuntimeError) as exc:
        _warn_degraded("prompt_vault.resolve", exc)

    # 2. Standalone fallback: <repo>/.ops/prompts/<Name>.md|.txt and ~/.config/fractalpus/prompts/<Name>.md|.txt
    search_dirs: list[Path] = []
    if repo_root is not None:
        search_dirs.append(Path(repo_root) / ".ops" / "prompts")
    search_dirs.append(Path.home() / ".config" / "fractalpus" / "prompts")

    target_lower = name.lower()
    for base_dir in search_dirs:
        if not base_dir.is_dir():
            continue
        for ext in (".md", ".txt"):
            exact = base_dir / f"{name}{ext}"
            if exact.is_file():
                try:
                    return exact.read_text(encoding="utf-8-sig").strip()
                except OSError:
                    pass
        try:
            for entry in sorted(base_dir.iterdir()):
                if not entry.is_file():
                    continue
                if entry.suffix.lower() not in (".md", ".txt"):
                    continue
                if entry.stem.lower() == target_lower:
                    try:
                        return entry.read_text(encoding="utf-8-sig").strip()
                    except OSError:
                        pass
        except OSError:
            pass
    return ""


def resolve_human_pcp_anchor_text(
    anchor: dict[str, Any] | None,
    *,
    repo_root: Path | None = None,
) -> str:
    """Resolve the combined text for a human PCP anchor (expanding `prompt_ref` if set)."""
    if not isinstance(anchor, dict):
        return ""
    if not anchor.get("active", False) or anchor.get("paused", False):
        return ""
    parts: list[str] = []
    prompt_ref = anchor.get("prompt_ref")
    if isinstance(prompt_ref, str) and prompt_ref.strip():
        resolved_ref = _resolve_prompt_ref_text(prompt_ref, repo_root=repo_root)
        if resolved_ref:
            parts.append(resolved_ref)
        else:
            parts.append(f"@prompt:{prompt_ref.strip()}")
    inline_text = anchor.get("inline_text")
    if isinstance(inline_text, str) and inline_text.strip():
        parts.append(inline_text.strip())
    return "\n\n".join(parts)


def _consume_human_pcp_anchor_for_compaction(
    *,
    repo_root: Path | None,
    conversation_id: str,
    artifact_dir: Path | None,
) -> str:
    """If an active non-paused human anchor exists, increment its counter and return formatted block."""
    path, doc = load_human_pcp_anchor(
        repo_root=repo_root,
        conversation_id=conversation_id or None,
        artifact_dir=artifact_dir,
    )
    if path is None or doc is None:
        return ""
    if not doc.get("active", False) or doc.get("paused", False):
        return ""
    body = resolve_human_pcp_anchor_text(doc, repo_root=repo_root)
    if not body:
        return ""

    now = _utc_now_iso()
    survived = _sanitize_nonneg_int(doc.get("compactions_survived"), 0) + 1
    updated = dict(doc)
    updated["compactions_survived"] = survived
    updated["last_injected_at"] = now
    updated["updated_at"] = now
    try:
        _atomic_write_json(path, updated)
    except OSError as exc:
        _warn_degraded("human_pcp_anchor.write", exc)

    scope_label = str(doc.get("scope") or "conversation")
    return (
        f"## [HUMAN PCP ANCHOR | scope={scope_label} | compactions_survived={survived}]\n"
        f"{body}\n"
        f"_Manage anchor: [pcp](slashCommand;pcp) · Prompts: [pp](slashCommand;pp) · "
        f"Guide: [guide](slashCommand;guide) · Compact: [compact](slashCommand;compact)_"
    )


def format_rotation_health_pointer(ws_root: Path | None, *, max_chars: int = 260) -> str:
    """Return a crisp fail-open (<5ms, pure stdlib) rotation health pointer for board & autopilot."""
    board_part = "missing"
    ap_part = "missing"
    if ws_root is not None:
        ops_dir = Path(ws_root) / ".ops"
        board_path = ops_dir / "board_audit_cache.json"
        if board_path.is_file():
            try:
                bdata = json.loads(board_path.read_text(encoding="utf-8-sig"))
                if isinstance(bdata, dict):
                    findings = bdata.get("total_findings", "unknown")
                    stale_ip = bdata.get("stale_in_progress", "unknown")
                    starved = bdata.get("starved_mega_epics", "unknown")
                    age_s: str | int = "unknown"
                    epoch = _parse_portfolio_fetched_epoch(bdata)
                    if epoch is not None:
                        age_s = f"{max(0, int(time.time() - epoch))}s"
                    elif bdata.get("stale") is True:
                        age_s = "stale"
                    board_part = f"findings={findings}, stale_in_progress={stale_ip}, starved={starved}, age={age_s}"
                else:
                    board_part = "unknown"
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                board_part = "unknown"

        ap_path = ops_dir / "autopilot_status.json"
        if ap_path.is_file():
            try:
                adata = json.loads(ap_path.read_text(encoding="utf-8-sig"))
                if isinstance(adata, dict):
                    status = str(adata.get("status") or "unknown")
                    pid = adata.get("pid", "unknown")
                    raw_subs = adata.get("active_subsystems")
                    if isinstance(raw_subs, list) and raw_subs:
                        subs = ",".join(str(s) for s in raw_subs if s)
                    elif isinstance(raw_subs, str) and raw_subs.strip():
                        subs = raw_subs.strip()
                    else:
                        subs = "unknown"
                    ap_part = f"status={status}, pid={pid}, subsystems={subs}"
                else:
                    ap_part = "unknown"
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                ap_part = "unknown"

    line = (
        f"[ROTATION-CHECK] Verify live board (.ops/board_audit_cache.json: {board_part}) "
        f"& lights-out autopilot ({ap_part}) — do NOT spawn manual CoS farms."
    )
    return _trim_with_ellipsis(line, max_chars) if len(line) > max_chars else line


def _load_living_memory_cell() -> Any | None:
    """Lazy-load pure-stdlib ``hooks/session_start_cells/living_memory_cell.py``."""
    mod_name = "hooks.session_start_cells.living_memory_cell"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    cell_path = _HOOKS_DIR / "session_start_cells" / "living_memory_cell.py"
    if not cell_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location(mod_name, str(cell_path))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod
    except (OSError, ImportError, SyntaxError, ValueError, RuntimeError):
        sys.modules.pop(mod_name, None)
        return None


def build_living_issue_context_anchor(
    ws_root: Path | None,
    card: Any,
    *,
    max_chars: int = 900,
) -> str:
    """Build offline bounded ``[LIVING ISSUE CONTEXT]`` anchor for compaction recovery."""
    if ws_root is None or not isinstance(card, dict):
        return ""
    epic = card.get("epic_issue")
    ticket = card.get("ticket_issue")
    if not epic and not ticket:
        return ""
    cell = _load_living_memory_cell()
    if cell is None:
        return ""
    fmt_fn = getattr(cell, "format_living_memory_banner", None)
    if not callable(fmt_fn):
        return ""
    raw_globs = card.get("owned_globs")
    owned_globs = [str(g).strip() for g in raw_globs if str(g).strip()] if isinstance(raw_globs, list) else None
    try:
        return str(
            fmt_fn(
                ws_root,
                level=str(card.get("level") or "L2"),
                epic_issue=epic,
                ticket_issue=ticket,
                role=str(card.get("role") or "").strip() or None,
                owned_globs=owned_globs,
                max_chars=max_chars,
            )
            or ""
        ).strip()
    except (TypeError, ValueError, OSError, RuntimeError):
        return ""


def _handle_pre_invocation_pcp(payload: dict[str, Any]) -> dict[str, Any]:
    transcript_path = _extract_transcript_path(payload)
    if not transcript_path:
        return {}

    conv_id = _extract_conv_id(payload)
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None

    pe = _get_pcp_engine()
    state_paths = _primary_and_fallback_state_files(payload)
    with _state_rmw_lock(state_paths, conv_id):
        state = _load_state(state_paths, conv_id, transcript_path)

        prev_offset = _sanitize_nonneg_int(state.get("last_offset"), 0)
        known_ids = _dedupe_strs(state.get("checkpoint_ids"))
        scan = pe.scan_transcript_checkpoints(
            transcript_path,
            last_offset=prev_offset,
            known_ids=known_ids,
            prev_fingerprint=str(state.get("fingerprint") or ""),
        )
        if not scan["exists"]:
            return {}

        new_offset = _sanitize_nonneg_int(scan["new_offset"], prev_offset)
        replaced = bool(scan["replaced"])
        prev_steps = _sanitize_nonneg_int(state.get("steps"), 0)
        prev_emitted_sig = str(state.get("telemetry_emitted_sig") or "")
        prev_schema = str(state.get("schema_version") or "")

        raw_init_steps = payload.get("initialNumSteps")
        init_steps = raw_init_steps if (_is_int_not_bool(raw_init_steps) and raw_init_steps >= 0) else 0

        if replaced:
            _reset_telemetry_accumulators(state)
            injected_ids: list[str] = []
            delta_start = 0
        else:
            injected_ids = _dedupe_strs(state.get("injected_checkpoint_ids"))
            delta_start = prev_offset

        delta_ok = True
        if new_offset > delta_start:
            delta_ok = _scan_telemetry_delta(transcript_path, delta_start, new_offset, state)

        injected_set = set(injected_ids)
        all_ids: list[str] = _dedupe_strs(scan["checkpoint_ids"])
        uninjected = [cp_id for cp_id in all_ids if cp_id not in injected_set]

        if not delta_ok and not uninjected:
            return {}

        effective_offset = new_offset if delta_ok else delta_start

        state["fingerprint"] = scan["fingerprint"]
        state["last_offset"] = effective_offset
        state["checkpoint_ids"] = all_ids
        state["checkpoint_count"] = len(all_ids)
        state["compactions"] = len(all_ids)
        state["steps"] = max(_sanitize_nonneg_int(state.get("steps"), 0), init_steps)

        snapshot = build_telemetry_snapshot(state, conv_id)
        snap_sig = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
        telemetry_changed = snap_sig != prev_emitted_sig
        state_changed = (
            replaced
            or effective_offset != prev_offset
            or int(state["steps"]) != prev_steps
            or telemetry_changed
            or prev_schema != SCHEMA_VERSION
        )

        if not uninjected:
            if not state_changed:
                return {}
            state["injected_checkpoint_ids"] = injected_ids
            sidecar_updated = False
            if telemetry_changed:
                ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
                cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
                card, _, _ = _resolve_shift_card_with_worktree_fallback(conv_id, art_path, cwd, ws_paths)
                wrote = _write_telemetry_sidecar(card, conv_id, snapshot)
                if wrote is True:
                    state["telemetry_emitted_sig"] = snap_sig
                    sidecar_updated = True
            if replaced or effective_offset != prev_offset or int(state["steps"]) != prev_steps or prev_schema != SCHEMA_VERSION or sidecar_updated:
                _save_state(state_paths, state)
            return {}

        newest_id = uninjected[-1]
        newest_step = scan["latest_step_index"]
        if newest_step is None and newest_id.startswith("step:"):
            try:
                newest_step = int(newest_id.split(":", 1)[1])
            except ValueError:
                newest_step = None

        ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
        ws_root = pe.resolve_workspace_root(cwd, ws_paths)

        card, card_source, _ = _resolve_shift_card_with_worktree_fallback(conv_id, art_path, cwd, ws_paths)
        rendered = pe.render_pcp(
            card=card,
            card_source=card_source,
            workspace_root=ws_root,
            checkpoint_count=len(all_ids),
            checkpoint_step=newest_step,
            output_format="markdown",
        )

        max_pcp_chars = int(getattr(pe, "MAX_PCP_CHARS", 8192))
        portfolio_anchor = (
            format_strategic_portfolio_anchor(ws_root, max_chars=_MAX_PORTFOLIO_ANCHOR_CHARS)
            if ws_root is not None
            else ""
        )
        ghost_hands_hint = build_ghost_hands_readiness_hint(ws_root)
        human_pcp_block = _consume_human_pcp_anchor_for_compaction(
            repo_root=ws_root,
            conversation_id=conv_id,
            artifact_dir=art_path,
        )
        task_ctx = str(card.get("slot") or card.get("role") or conv_id) if isinstance(card, dict) else conv_id
        living_issue_anchor = build_living_issue_context_anchor(ws_root, card)
        trail = format_compaction_trail(state, max_chars=_MAX_COMPACTION_TRAIL_CHARS)
        if rendered["rotation_triggered"]:
            rotation_pointer = format_rotation_health_pointer(ws_root)
            anchor_block = "\n\n".join(
                part
                for part in (human_pcp_block, rotation_pointer, living_issue_anchor, portfolio_anchor, ghost_hands_hint, trail)
                if part
            )
        else:
            portal_reflex_hint = build_portal_skill_reflex_hint(ws_root, task_context=task_ctx)
            cap_hints = _build_and_record_capability_hints(ws_root, conv_id, newest_id, task_ctx, state)
            anchor_block = "\n\n".join(
                part
                for part in (
                    human_pcp_block,
                    living_issue_anchor,
                    portfolio_anchor,
                    ghost_hands_hint,
                    portal_reflex_hint,
                    cap_hints,
                    trail,
                )
                if part
            )
        final_text = _append_compaction_trail(rendered["text"], anchor_block, max_pcp_chars)

        if telemetry_changed or uninjected:
            wrote = _write_telemetry_sidecar(card, conv_id, snapshot)
            if wrote is True:
                state["telemetry_emitted_sig"] = snap_sig

        state["injected_checkpoint_ids"] = list(all_ids)
        state["last_injected_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if rendered["rotation_triggered"]:
            state["rotation_triggered_at_count"] = len(all_ids)
        _save_state(state_paths, state)

        return _format_system_message(payload, final_text)


def _run_self_test() -> int:
    pe = _get_pcp_engine()
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "demo_repo"
        (root / ".ops" / "pcp").mkdir(parents=True)
        (root / ".ops" / "fractalpus.json").write_text(
            json.dumps({"shift_budgets": {"pcp_rotation_compactions": 2}}),
            encoding="utf-8",
        )
        (root / ".ops" / "pcp" / "project.md").write_text(
            "## Project Overlay — SelfTest\n- Zero monkey's paw.\n", encoding="utf-8"
        )
        art = Path(td) / "art"
        tr = Path(td) / "transcript.jsonl"
        cid = "conv-pcp-test-1"

        pe.mint_shift_card(
            conversation_id=cid,
            level="L1",
            role="coordinator",
            slot="l1_test_shift",
            parent_conversation_id="conv-l0",
            workspace_root=root,
            custom_pins=["Verify CHECKPOINT debounce"],
            strict_index=True,
        )

        # 1. Normal chat mentioning "compaction" + unfinished RUNNING checkpoint -> {}
        tr.write_text(
            json.dumps({"step_index": 1, "source": "USER", "type": "USER_INPUT", "content": "let us discuss compaction"}) + "\n"
            + json.dumps({"step_index": 2, "source": "SYSTEM", "type": "CHECKPOINT", "status": "RUNNING", "content": "running"}) + "\n",
            encoding="utf-8",
        )
        base_payload = {
            "conversationId": cid,
            "transcriptPath": str(tr),
            "artifactDirectoryPath": str(art),
            "cwd": str(root),
            "invocationNum": 3,
            "initialNumSteps": 3,
        }
        assert handle_pre_invocation(base_payload) == {}

        # 2. Fast-path in-process check on unchanged file (< 5 ms)
        t0 = time.perf_counter()
        assert handle_pre_invocation(base_payload) == {}
        dt_ms = (time.perf_counter() - t0) * 1000.0
        assert dt_ms < 50.0, f"Unexpectedly slow fast-path: {dt_ms:.2f} ms"

        # 3. Mid-turn CHECKPOINT #1 (invocationNum=4!) -> injects DRY PCP without rotation trigger
        with tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 210, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE",
                "created_at": "2026-12-17T22:06:08Z", "content": "# Resuming from a compaction\n...",
            }) + "\n")
        r1 = handle_pre_invocation(dict(base_payload, invocationNum=4, initialNumSteps=211))
        assert list(r1.keys()) == ["injectSteps", "terminationBehavior"] and r1["terminationBehavior"] == ""
        msg1 = r1["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "level=L1 | role=coordinator" in msg1
        assert "Verify CHECKPOINT debounce" in msg1
        assert "Zero monkey's paw." in msg1
        assert "[SHIFT_ROTATION_TRIGGER]" not in msg1

        # 4. Immediate next call debounces cleanly to {}
        assert handle_pre_invocation(dict(base_payload, invocationNum=5, initialNumSteps=212)) == {}

        # 5. CHECKPOINT #2 -> injects DRY PCP PLUS [SHIFT_ROTATION_TRIGGER]
        with tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 380, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE",
                "created_at": "2026-12-17T23:10:00Z", "content": "# Resuming from a compaction\n...",
            }) + "\n")
        r2 = handle_pre_invocation(dict(base_payload, invocationNum=0, initialNumSteps=381))
        msg2 = r2["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "[SHIFT_ROTATION_TRIGGER]" in msg2
        assert "Excellent work. Your shift is over. The mission continues." in msg2

        # 6. Next call after CHECKPOINT #2 debounces to {}
        assert handle_pre_invocation(dict(base_payload, invocationNum=1, initialNumSteps=382)) == {}

        # 7. Truncated & replaced transcript with lower step_index=19 MUST re-fire (Astra P1 #5!)
        tr.write_text(
            json.dumps({"step_index": 19, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "fresh"}) + "\n",
            encoding="utf-8",
        )
        r3 = handle_pre_invocation(dict(base_payload, invocationNum=0, initialNumSteps=20))
        assert "checkpoint_step=19" in r3["injectSteps"][0]["systemMessage"]["systemMessage"], r3

        # 8. Anchored compaction trail: 15-cap dedup touched_files, 5-cap recent_failures, <800 chars, <=MAX_PCP_CHARS, reset
        tr_trail = Path(td) / "transcript_trail.jsonl"
        cid_trail = "conv-pcp-trail-1"
        art_trail = Path(td) / "art_trail"
        pe.mint_shift_card(
            conversation_id=cid_trail,
            level="L2",
            role="builder",
            slot="l2_trail_test",
            parent_conversation_id="conv-l1",
            workspace_root=root,
            custom_pins=["Keep compaction trail intact"],
            strict_index=True,
        )
        tool_calls: list[dict[str, Any]] = []
        # Edit 18 distinct files (mix backslashes + ./ prefix) and re-edit file_00 to verify LRU dedup
        for i in range(18):
            if i == 0:
                p = r".\src\mod_00.py"
            else:
                p = f"src/mod_{i:02d}.py"
            tool_calls.append({"name": "write_to_file", "args": {"Path": p}})
        tool_calls.append({"name": "apply_patch", "args": {"patch": "*** Begin Patch\n*** Update File: src/mod_00.py\n*** End Patch"}})
        # Emit 7 commands: 6 non-zero failures + 1 zero exit (must keep last 5 non-zero)
        exit_codes: list[int] = []
        for i in range(7):
            cmd = f"pytest tests/test_case_{i:02d}.py " + ("--verbose " * 15)
            tool_calls.append({"name": "run_command", "args": {"CommandLine": cmd}})
            exit_codes.append(0 if i == 3 else (i + 1))

        lines = [json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "tool_calls": tool_calls})]
        for idx, ec in enumerate(exit_codes, start=2):
            lines.append(json.dumps({"step_index": idx, "source": "MODEL", "type": "GENERIC", "exit_code": ec}))
        lines.append(json.dumps({
            "step_index": 20, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "cp-trail",
        }))
        tr_trail.write_text("\n".join(lines) + "\n", encoding="utf-8")

        trail_payload = {
            "conversationId": cid_trail,
            "transcriptPath": str(tr_trail),
            "artifactDirectoryPath": str(art_trail),
            "cwd": str(root),
            "invocationNum": 0,
            "initialNumSteps": 21,
        }
        r_trail = handle_pre_invocation(trail_payload)
        msg_trail = r_trail["injectSteps"][0]["systemMessage"]["systemMessage"]
        max_pcp = int(getattr(pe, "MAX_PCP_CHARS", 8192))
        assert len(msg_trail) <= max_pcp, f"Exceeded MAX_PCP_CHARS: {len(msg_trail)} > {max_pcp}"
        assert "## Anchored Compaction Trail" in msg_trail, msg_trail
        assert "src/mod_00.py" in msg_trail, msg_trail
        assert "rc=7" in msg_trail, msg_trail

        st_trail = _load_state(_primary_and_fallback_state_files(trail_payload), cid_trail, str(tr_trail))
        assert len(st_trail["touched_files"]) == _MAX_TOUCHED_FILES, st_trail["touched_files"]
        assert st_trail["touched_files"][-1] == "src/mod_00.py", st_trail["touched_files"]
        assert "src/mod_01.py" not in st_trail["touched_files"]
        assert "src/mod_03.py" not in st_trail["touched_files"]
        assert "src/mod_04.py" in st_trail["touched_files"]
        assert len(st_trail["recent_failures"]) == _MAX_RECENT_FAILURES, st_trail["recent_failures"]
        assert [f["exit_code"] for f in st_trail["recent_failures"]] == [2, 3, 5, 6, 7], st_trail["recent_failures"]
        assert all(len(f["cmd"]) <= _MAX_FAILURE_CMD_CHARS for f in st_trail["recent_failures"])

        trail_only = format_compaction_trail(st_trail)
        assert 0 < len(trail_only) < 800, f"Trail too long: {len(trail_only)}"

        # Ensure _append_compaction_trail enforces MAX_PCP_CHARS and preserves SHIFT_ROTATION_TRIGGER
        huge_base = "X" * 8000 + "\n\n## [SHIFT_ROTATION_TRIGGER]\nRotate now."
        capped = _append_compaction_trail(huge_base, trail_only, max_pcp)
        assert len(capped) <= max_pcp
        assert "## [SHIFT_ROTATION_TRIGGER]" in capped
        assert "## Anchored Compaction Trail" in capped

        # Legacy pending_ci_checks without pending_commands stays aligned on load
        legacy_state_path = art_trail / "scratch" / ".pcp_state.json"
        legacy_obj = json.loads(legacy_state_path.read_text(encoding="utf-8"))
        legacy_obj["pending_ci_checks"] = [True, False]
        legacy_obj.pop("pending_commands", None)
        legacy_state_path.write_text(json.dumps(legacy_obj), encoding="utf-8")
        reloaded = _load_state([legacy_state_path], cid_trail, str(tr_trail))
        assert len(reloaded["pending_ci_checks"]) == 2
        assert len(reloaded["pending_commands"]) == 2

        # Transcript replace resets touched_files, recent_failures, and pending_commands
        tr_trail.write_text(
            json.dumps({"step_index": 3, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "reset"}) + "\n",
            encoding="utf-8",
        )
        r_reset = handle_pre_invocation(dict(trail_payload, initialNumSteps=4))
        msg_reset = r_reset["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "## Anchored Compaction Trail" not in msg_reset
        st_reset = _load_state(_primary_and_fallback_state_files(trail_payload), cid_trail, str(tr_trail))
        assert st_reset["touched_files"] == []
        assert st_reset["recent_failures"] == []
        assert st_reset["pending_commands"] == []

        # 9. Ghost Hands readiness hint injection (guarded when autonomic_bootstrap.py is present)
        if _load_autonomic_bootstrap() is not None:
            saved_disable = os.environ.get("FRACTALPUS_DISABLE_GHOST_HANDS_HINT")
            kill_switch_path = root / ".ops" / "ghost_hands_kill_switch"
            try:
                os.environ.pop("FRACTALPUS_DISABLE_GHOST_HANDS_HINT", None)
                kill_switch_path.unlink(missing_ok=True)
                tr_gh = Path(td) / "transcript_gh.jsonl"
                cid_gh = "conv-pcp-gh-1"
                art_gh = Path(td) / "art_gh"
                pe.mint_shift_card(
                    conversation_id=cid_gh,
                    level="L2",
                    role="builder",
                    slot="l2_gh_test",
                    parent_conversation_id="conv-l1",
                    workspace_root=root,
                    custom_pins=["Verify Ghost Hands hint"],
                    strict_index=True,
                )
                tr_gh.write_text(
                    json.dumps({"step_index": 1, "source": "USER", "type": "USER_INPUT", "content": "ping"}) + "\n",
                    encoding="utf-8",
                )
                gh_payload = {
                    "conversationId": cid_gh,
                    "transcriptPath": str(tr_gh),
                    "artifactDirectoryPath": str(art_gh),
                    "cwd": str(root),
                    "invocationNum": 0,
                    "initialNumSteps": 2,
                }
                # Normal non-checkpoint call still returns {} (zero Ghost Hands hint leak)
                assert handle_pre_invocation(gh_payload) == {}

                # Checkpoint recovery injects [GHOST HANDS READY] and stays <= MAX_PCP_CHARS
                with tr_gh.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "step_index": 10, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "gh-ready",
                    }) + "\n")
                r_gh_ready = handle_pre_invocation(dict(gh_payload, initialNumSteps=11))
                msg_gh_ready = r_gh_ready["injectSteps"][0]["systemMessage"]["systemMessage"]
                assert len(msg_gh_ready) <= max_pcp, f"Exceeded MAX_PCP_CHARS: {len(msg_gh_ready)} > {max_pcp}"
                assert "[GHOST HANDS READY]" in msg_gh_ready, msg_gh_ready

                # With kill switch present, checkpoint recovery injects [GHOST HANDS PAUSED]
                kill_switch_path.write_text("paused\n", encoding="utf-8")
                with tr_gh.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "step_index": 20, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "gh-paused",
                    }) + "\n")
                r_gh_paused = handle_pre_invocation(dict(gh_payload, initialNumSteps=21))
                msg_gh_paused = r_gh_paused["injectSteps"][0]["systemMessage"]["systemMessage"]
                assert len(msg_gh_paused) <= max_pcp, f"Exceeded MAX_PCP_CHARS: {len(msg_gh_paused)} > {max_pcp}"
                assert "[GHOST HANDS PAUSED]" in msg_gh_paused, msg_gh_paused
                kill_switch_path.unlink(missing_ok=True)

                # FRACTALPUS_DISABLE_GHOST_HANDS_HINT=1 suppresses the hint
                os.environ["FRACTALPUS_DISABLE_GHOST_HANDS_HINT"] = "1"
                with tr_gh.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "step_index": 30, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "gh-disabled",
                    }) + "\n")
                r_gh_disabled = handle_pre_invocation(dict(gh_payload, initialNumSteps=31))
                msg_gh_disabled = r_gh_disabled["injectSteps"][0]["systemMessage"]["systemMessage"]
                assert len(msg_gh_disabled) <= max_pcp, f"Exceeded MAX_PCP_CHARS: {len(msg_gh_disabled)} > {max_pcp}"
                assert "[GHOST HANDS READY]" not in msg_gh_disabled, msg_gh_disabled
                assert "[GHOST HANDS PAUSED]" not in msg_gh_disabled, msg_gh_disabled
            finally:
                kill_switch_path.unlink(missing_ok=True)
                if saved_disable is None:
                    os.environ.pop("FRACTALPUS_DISABLE_GHOST_HANDS_HINT", None)
                else:
                    os.environ["FRACTALPUS_DISABLE_GHOST_HANDS_HINT"] = saved_disable
            print("PASS: Ghost Hands readiness hint self-test verified (no-leak, READY, PAUSED, disabled).")

    print(f"PASS: all 8 pcp_recovery_hook checks verified (in-process fast-path={dt_ms:.2f} ms, RUNNING ignored, mid-turn CP#1, debounce, CP#2 rotation, transcript-replace reset, compaction trail buffers & caps).")
    return 0


def main() -> None:
    _ensure_utf8_stdio()
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        raise SystemExit(_run_self_test())
    try:
        env = _get_hook_envelope()
        if env is not None and callable(getattr(env, "read_stdin_json", None)):
            payload = env.read_stdin_json(default=None)
        else:
            stdin_buf = getattr(sys.stdin, "buffer", None)
            if stdin_buf is not None:
                raw = stdin_buf.read().decode("utf-8-sig", errors="replace")
            else:
                raw = sys.stdin.read().lstrip("\ufeff")
            payload = json.loads(raw) if raw.strip() else None
        if not isinstance(payload, dict):
            _emit_response({}, flush=True)
            return
        res, commit_fn = handle_pre_invocation_with_commit(payload)
        _emit_response(res, flush=True)
        commit_fn()
    except Exception as exc:
        _warn_degraded("main", exc)
        _emit_response({}, flush=True)


if __name__ == "__main__":
    main()
