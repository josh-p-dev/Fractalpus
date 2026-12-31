"""Cross-harness PostToolUse hook for DONE.json wake-ups, spool filtering, and telemetry.

Reads the PostToolUse JSON payload from stdin (fail-open: always exits 0 on
malformed payloads, non-matching tools, missing files, or notifier errors).

When a file-edit tool (Antigravity, Claude, or Codex aliases) targets a file
whose basename is `DONE.json` (case-insensitive), this hook:
  1. Loads `DONE.json` from disk (UTF-8 / UTF-8-BOM safe).
  2. Resolves `parent_conversation_id` from `DONE.json` (or sibling `pcp_card.json`).
  3. Optionally runs `jev_gates.audit_done_receipt` when explicitly enabled.
  4. Synchronously calls `org_bus.send_conversation_message()` with a `[DONE]` payload.

For shell execution tools (`run_command` and aliases), dispatches once to
`hooks/tool_output_spooled_filter.py` (`handle_post_tool_use`) to spool
oversized output and emit a compact `[SPOOL RECEIPT]` card.

Whenever any tool call references a spool file matching
`tool_spools/<sha256>.txt`, appends a `reread_spool_occurred` telemetry event
to `<ops_dir>/routing_ledger.jsonl` (fail-open).
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import inspect
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
import types
from typing import Any, Callable, Iterator

# A directly executed isolated script has no checkout on its import path.
# Bind the same sibling namespace as the PreToolUse dispatcher so the saved
# source advisory and the envelope both come from this plugin copy.
if not __package__ and "hooks" not in sys.modules:
    _package = types.ModuleType("hooks")
    _package.__path__ = [str(Path(__file__).resolve().parent)]
    _package.__package__ = "hooks"
    sys.modules["hooks"] = _package

try:
    from hooks import _hook_envelope as _env
except ImportError:
    try:
        import _hook_envelope as _env  # type: ignore[no-redef]
    except ImportError:
        _env_path = Path(__file__).resolve().parent / "_hook_envelope.py"
        _env_spec = importlib.util.spec_from_file_location("hooks._hook_envelope", _env_path)
        if _env_spec is None or _env_spec.loader is None:
            raise ImportError(f"Cannot load _hook_envelope from {_env_path}")
        _env = importlib.util.module_from_spec(_env_spec)  # type: ignore[assignment]
        sys.modules.setdefault("hooks._hook_envelope", _env)
        _env_spec.loader.exec_module(_env)  # type: ignore[union-attr]

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
_BOARD_CACHE: dict[str, Any] = {}
_CONFLICT_HAZARD_RE = re.compile(
    r"\b(?:merge conflict|conflict\s*\(|both modified:|rebase conflict)\b",
    re.IGNORECASE,
)
_TEST_CMD_RE = re.compile(
    r"\b(?:pytest|unittest|npm\s+test|pnpm\s+test|cargo\s+test|go\s+test|vitest|jest)\b",
    re.IGNORECASE,
)
_PR_CREATE_RE = re.compile(r"\bgh\s+pr\s+create\b", re.IGNORECASE)
_CMD_ARG_KEYS: tuple[str, ...] = ("CommandLine", "command", "cmd", "script")
_RESULT_CONTAINER_KEYS: tuple[str, ...] = (
    "toolResult",
    "tool_response",
    "response",
    "tool_output",
    "result",
)
_PATH_TOKEN_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+[/\\])+[A-Za-z0-9_.-]+\.[A-Za-z0-9]+|[A-Za-z0-9_.-]+\.(?:py|pyi|json|jsonl|md|ts|tsx|js|jsx|toml|ya?ml|sh|ps1)"
)


def _get_stigmergy_api() -> tuple[Any, Any, Any] | None:
    """Lazy-import canonical stigmergic board helpers (fail-open)."""
    try:
        from fractalpus.stigmergic_board import (
            StigmergicBoard,
            resolve_shared_board_dir,
            sanitize_public_text,
        )

        return StigmergicBoard, resolve_shared_board_dir, sanitize_public_text
    except Exception as exc:  # noqa: BLE001
        print(f"[post_tool_use] stigmergy import error: {exc}", file=sys.stderr)
        return None


def _get_merkle_append_fn() -> Any | None:
    """Lazy-import canonical Merkle hook provenance appender (fail-open)."""
    try:
        from fractalpus.merkle_provenance import append_hook_provenance_receipt

        return append_hook_provenance_receipt
    except Exception as exc:  # noqa: BLE001
        print(f"[post_tool_use] merkle import error: {exc}", file=sys.stderr)
        return None


def _get_cached_board(anchor: Path) -> Any | None:
    """Return a cached `StigmergicBoard` for the resolved shared board root (refusing plugin dirs)."""
    if _is_plugin_install_dir(anchor):
        return None
    api = _get_stigmergy_api()
    if api is None:
        return None
    board_cls, resolve_fn, _ = api
    board_dir = resolve_fn(repo_path=anchor)
    board_path = Path(board_dir)
    if _is_plugin_install_dir(board_path) or _is_plugin_install_dir(board_path.parent):
        return None
    key = str(board_dir)
    cached = _BOARD_CACHE.get(key)
    if cached is not None and cached.db_path.is_file():
        return cached
    board = board_cls(board_dir=board_dir)
    _BOARD_CACHE[key] = board
    return board


def _sanitize_text_safe(text: str, sanitize_fn: Any | None = None) -> str:
    raw = str(text or "")
    if sanitize_fn is None:
        api = _get_stigmergy_api()
        sanitize_fn = api[2] if api is not None else None
    if callable(sanitize_fn):
        try:
            return str(sanitize_fn(raw))
        except Exception:  # noqa: BLE001
            pass
    try:
        return str(_env.redact_secret_text(raw, max_len=0))
    except Exception:  # noqa: BLE001
        return "<REDACTED>"


def _extract_command_string(tool_input: Mapping[str, Any]) -> str:
    for key in _CMD_ARG_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_outcome_fields(payload: Mapping[str, Any]) -> tuple[int | None, bool, str]:
    """Return `(exit_code, is_error, diagnostic_text)` from a PostToolUse payload."""
    exit_code: int | None = None
    is_error = False
    diag_parts: list[str] = []

    containers: list[Mapping[str, Any]] = [payload]
    for key in _RESULT_CONTAINER_KEYS:
        val = payload.get(key)
        if isinstance(val, Mapping):
            containers.append(val)

    for container in containers:
        if exit_code is None:
            for code_key in ("exit_code", "returncode", "exitCode"):
                raw_code = container.get(code_key)
                if isinstance(raw_code, int) and not isinstance(raw_code, bool):
                    exit_code = raw_code
                    break
        if container.get("is_error") is True:
            is_error = True
        status_raw = container.get("status")
        if isinstance(status_raw, str):
            low = status_raw.strip().lower()
            if low in ("error", "err", "fail", "failed", "exception", "timeout"):
                is_error = True
        for text_key in ("error", "stderr", "output", "stdout", "message"):
            raw_text = container.get(text_key)
            if isinstance(raw_text, str) and raw_text.strip():
                if text_key == "error":
                    is_error = True
                diag_parts.append(raw_text.strip()[:400])

    if exit_code is not None and exit_code != 0:
        is_error = True
    return exit_code, is_error, " ".join(diag_parts)[:600]


def _relative_scope(target_path: Path, anchor: Path) -> str:
    try:
        root = _find_config_repo_root(target_path)
        rel = target_path.resolve().relative_to(root.resolve())
        return rel.as_posix()
    except (ValueError, OSError):
        pass
    try:
        rel = target_path.resolve().relative_to(anchor.resolve())
        return rel.as_posix()
    except (ValueError, OSError):
        return target_path.name or "file"


def _derive_command_scope(command: str) -> str:
    if _PR_CREATE_RE.search(command):
        return "git/pr"
    match = _PATH_TOKEN_RE.search(command)
    if match:
        token = match.group(0).replace("\\", "/").lstrip("./")
        if _TEST_CMD_RE.search(command):
            return token if token.startswith("tests/") else f"tests/{token}"
        return token
    if _TEST_CMD_RE.search(command):
        return "tests/pytest"
    tokens = command.split()
    head = tokens[0].replace("\\", "/").rsplit("/", 1)[-1].lower() if tokens else "shell"
    for suffix in (".exe", ".cmd", ".bat", ".ps1"):
        if head.endswith(suffix):
            head = head[: -len(suffix)]
            break
    head_clean = re.sub(r"[^a-z0-9_.-]+", "_", head).strip("_") or "shell"
    return f"cmd/{head_clean}"


def _emit_stigmergy_signal(
    *,
    anchor: Path,
    kind: str,
    scope: str,
    summary: str,
    evidence: str = "",
    author_cid: str = "",
    ttl_seconds: float = 1800.0,
    tags: tuple[str, ...] = (),
) -> bool:
    """Deposit a secret-redacted pheromone to the shared StigmergicBoard (fail-open)."""
    try:
        api = _get_stigmergy_api()
        if api is None:
            return False
        _, _, sanitize_fn = api
        board = _get_cached_board(anchor)
        if board is None:
            return False
        safe_scope = _sanitize_text_safe(scope, sanitize_fn).replace("\\", "/").strip("/")
        if not safe_scope:
            safe_scope = "tool/unknown"
        safe_summary = _sanitize_text_safe(summary, sanitize_fn).strip()
        if not safe_summary:
            safe_summary = f"{kind} {safe_scope}"
        safe_summary = safe_summary[:240]
        safe_evidence = _sanitize_text_safe(evidence, sanitize_fn).strip()[:320] if evidence else None
        safe_tags = tuple(_sanitize_text_safe(t, sanitize_fn).strip() for t in tags if str(t).strip())
        board.post(
            kind=kind,
            scope=safe_scope,
            summary=safe_summary,
            evidence=safe_evidence,
            author_cid=author_cid,
            ttl_seconds=ttl_seconds,
            tags=safe_tags,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[post_tool_use] stigmergy post error: {exc}", file=sys.stderr)
        return False


def _is_plugin_install_dir(path: Path) -> bool:
    """Return True when ``path`` is a Fractalpus plugin install dir rather than a user repo."""
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    norm = resolved.as_posix().lower().rstrip("/")
    if "/.gemini/config/plugins/fractalpus/" in norm + "/" or "/_plugin_root/" in norm + "/":
        return True
    is_git_checkout = (resolved / ".git").exists()
    if not is_git_checkout:
        if (resolved / "_plugin_root").is_dir() or (resolved / "fractalpus" / "_plugin_root").is_dir():
            return True
        env_plugin = os.environ.get("PLUGIN_ROOT", "").strip()
        if env_plugin:
            try:
                plugin_res = Path(env_plugin).resolve()
                if not (plugin_res / ".git").exists() and (
                    resolved == plugin_res or plugin_res in resolved.parents
                ):
                    return True
            except OSError:
                pass
    return False


def _resolve_workspace_root_from_payload(
    payload: Mapping[str, Any] | None = None,
    *,
    fallback_path: Path | None = None,
) -> Path | None:
    """Resolve a non-plugin workspace root from payload/env/fallback candidates."""
    candidates: list[Path] = []
    if isinstance(payload, Mapping):
        raw_cwd = payload.get("cwd")
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            candidates.append(Path(raw_cwd.strip()))
        for key in ("workspacePaths", "workspace_paths", "workspace_roots"):
            raw_list = payload.get(key)
            if isinstance(raw_list, (list, tuple)):
                for item in raw_list:
                    if isinstance(item, str) and item.strip():
                        candidates.append(Path(item.strip()))
    env_ws = os.environ.get("FRACTALPUS_WORKSPACE_ROOT", "").strip()
    if env_ws:
        candidates.append(Path(env_ws))
    if fallback_path is not None:
        candidates.append(fallback_path)
    try:
        candidates.append(Path.cwd())
    except OSError:
        pass

    for cand in candidates:
        if _is_plugin_install_dir(cand):
            continue
        root = _env.find_repo_root(cand)
        if isinstance(root, Path) and not _is_plugin_install_dir(root):
            return root
        if isinstance(root, str) and root.strip():
            root_path = Path(root)
            if not _is_plugin_install_dir(root_path):
                return root_path
        if not _is_plugin_install_dir(cand):
            return cand
    return None


def _resolve_safe_ops_dir(
    anchor: Path | None,
    *,
    payload: Mapping[str, Any] | None = None,
) -> Path | None:
    """Resolve a non-plugin ``.ops`` directory, or return None to skip writes."""
    ws_root = None
    if anchor is not None and not _is_plugin_install_dir(anchor):
        ops = _env.resolve_ops_dir(anchor)
        ops_dir = ops if isinstance(ops, Path) else Path(ops) if ops else anchor / ".ops"
        if not _is_plugin_install_dir(ops_dir) and not _is_plugin_install_dir(ops_dir.parent):
            return ops_dir
    ws_root = _resolve_workspace_root_from_payload(payload, fallback_path=anchor)
    if ws_root is None or _is_plugin_install_dir(ws_root):
        return None
    ops = _env.resolve_ops_dir(ws_root)
    ops_dir = ops if isinstance(ops, Path) else Path(ops) if ops else ws_root / ".ops"
    if _is_plugin_install_dir(ops_dir) or _is_plugin_install_dir(ops_dir.parent):
        return None
    return ops_dir


def _emit_merkle_receipt(
    *,
    anchor: Path,
    tool_name: str,
    target_sha256: str,
    summary: str,
    exit_code: int,
    cid: str,
    payload: Mapping[str, Any] | None = None,
) -> bool:
    """Append a fast, secret-redacted Merkle provenance receipt (fail-open)."""
    try:
        append_fn = _get_merkle_append_fn()
        if append_fn is None:
            return False
        ops_dir = _resolve_safe_ops_dir(anchor, payload=payload)
        if ops_dir is None:
            return False
        ledger_path = ops_dir / "merkle_provenance.jsonl"
        safe_summary = _sanitize_text_safe(summary)[:240]
        append_fn(
            ledger_path,
            tool_name=tool_name,
            target_sha256=target_sha256,
            summary=safe_summary,
            exit_code=exit_code,
            cid=cid,
            actor="post_tool_use",
            fsync=False,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[post_tool_use] merkle append error: {exc}", file=sys.stderr)
        return False


def _compute_file_sha256_safe(path: Path, fallback_text: str) -> str:
    try:
        if path.is_file() and path.stat().st_size <= 2_000_000:
            return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        pass
    return hashlib.sha256(fallback_text.encode("utf-8", errors="replace")).hexdigest()


def _load_script_module(module_name: str, directory: Path | None = None) -> Any:
    """Load a module preferring an already-registered `sys.modules[module_name]`."""
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    if directory is None:
        mod = _env.load_script_module(module_name)
        sys.modules.setdefault(module_name, mod)
        return mod
    loader = _env.load_script_module
    try:
        params = inspect.signature(loader).parameters
        if "directory" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            return loader(module_name, directory=directory)
    except (TypeError, ValueError):
        pass
    module_path = directory / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {module_name} from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


_EDIT_TOOL_NAMES: frozenset[str] = frozenset({
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write",
    "edit",
    "apply_patch",
    "str_replace_editor",
    "create_file",
    "update_file",
    "patch_file",
    "multi_edit",
    "multiedit",
    "notebookedit",
})

_SHELL_TOOL_NAMES: frozenset[str] = frozenset({
    "run_command",
    "bash",
    "execute_command",
    "shell",
    "powershell",
    "exec_command",
    "terminal",
})

_PATH_ARG_KEYS: tuple[str, ...] = (
    "Path",
    "TargetFile",
    "path",
    "file_path",
    "target_file",
    "filePath",
)

_SPOOL_REF_RE = re.compile(
    r"((?:[^\s\"'<>|]+[/\\])?tool_spools[/\\]([0-9a-fA-F]{64})\.txt)",
    re.IGNORECASE,
)


def _extract_tool_name(payload: dict[str, Any]) -> str:
    event = _env.parse_hook_event(payload)
    return str(getattr(event, "tool_name", "") or "").strip()


def _extract_tool_input(payload: dict[str, Any]) -> dict[str, Any]:
    event = _env.parse_hook_event(payload)
    raw = getattr(event, "tool_input", None)
    return dict(raw) if isinstance(raw, Mapping) else {}


def _extract_target_path(tool_input: Mapping[str, Any]) -> str:
    for key in _PATH_ARG_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        data = _env.read_json_file(path)
        return dict(data) if isinstance(data, Mapping) else None
    except Exception as exc:  # noqa: BLE001
        print(f"[post_tool_use] failed to read JSON {path}: {exc}", file=sys.stderr)
        return None


def resolve_parent_conversation_id(done_path: Path, done_data: dict[str, Any]) -> str:
    """Resolve `parent_conversation_id` from DONE.json or sibling pcp_card.json."""
    for key in ("parent_conversation_id", "parent_cid"):
        val = str(done_data.get(key) or "").strip()
        if val:
            return val

    card_path = done_path.parent / "pcp_card.json"
    if card_path.is_file():
        card_data = _read_json_file(card_path)
        if card_data:
            for key in ("parent_conversation_id", "parent_cid"):
                val = str(card_data.get(key) or "").strip()
                if val:
                    return val

    return ""


_TERMINAL_OUTCOME_MAP: dict[str, tuple[str, str]] = {
    "completed": ("completed", "completed"),
    "done": ("completed", "completed"),
    "partial": ("partial", "partial"),
    "completed_partial": ("completed_partial", "partial"),
    "blocked": ("blocked", "blocked"),
    "blocked_partial": ("blocked_partial", "blocked"),
    "failed": ("failed", "failed"),
    "cancelled": ("cancelled", "cancelled"),
    "canceled": ("cancelled", "cancelled"),
}


def _normalize_terminal_state(done_data: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return `(terminal_status, outcome_kind, status_provenance)` for `done_data`."""
    raw_status = str(
        done_data.get("terminal_status") or done_data.get("status") or ""
    ).strip().lower()
    if not raw_status:
        raw_status = "completed"

    mapped = _TERMINAL_OUTCOME_MAP.get(raw_status)
    if mapped is not None:
        terminal_status, default_outcome = mapped
        provenance = f"{raw_status}->{terminal_status}" if raw_status != terminal_status else ""
    else:
        terminal_status = raw_status
        default_outcome = raw_status
        provenance = ""

    explicit_outcome = str(done_data.get("outcome_kind") or "").strip().lower()
    outcome_kind = explicit_outcome or default_outcome
    return terminal_status, outcome_kind, provenance


def build_done_message(
    done_path: Path,
    done_data: dict[str, Any],
    *,
    audit_result: Mapping[str, Any] | None = None,
) -> str:
    """Format a compact `[DONE]` wake-up notification for the parent conversation."""
    slot = str(done_data.get("slot") or "").strip() or done_path.parent.name
    cid = str(done_data.get("conversation_id") or "").strip() or "unknown"
    level = str(done_data.get("level") or "").strip() or "unknown"
    role = str(done_data.get("role") or "").strip() or "unknown"
    terminal_status, outcome_kind, provenance = _normalize_terminal_state(done_data)
    deliverable = str(done_data.get("deliverable_path") or "").strip()
    parts = [
        f"[DONE] slot={slot} level={level} role={role} status={terminal_status}",
        f"terminal_status={terminal_status}",
        f"outcome_kind={outcome_kind}",
        f"conversation_id={cid}",
        f"done_path={done_path}",
    ]
    if provenance:
        parts.append(f"status_provenance={provenance}")
    if deliverable:
        parts.append(f"deliverable_path={deliverable}")
    for field in ("error", "blocker", "no_change_rationale", "summary"):
        val = str(done_data.get(field) or "").strip()
        if val:
            compact = " ".join(val.split())
            if len(compact) > 240:
                compact = compact[:237] + "..."
            parts.append(f"{field}={compact}")
    if isinstance(audit_result, Mapping):
        if "claims_match_receipts" in audit_result:
            claims_match = audit_result.get("claims_match_receipts")
            parts.append(f"claims_match_receipts={claims_match}")
            if claims_match is False:
                audit_status = str(audit_result.get("status") or "mismatch").strip()
                parts.append(f"WARNING=claims_match_receipts_false(status={audit_status})")
        if "missing_deliverables" in audit_result:
            missing = audit_result.get("missing_deliverables")
            if isinstance(missing, (list, tuple)):
                missing_str = ",".join(str(item) for item in missing) if missing else "none"
            else:
                missing_str = str(missing) if missing else "none"
            parts.append(f"missing_deliverables={missing_str}")
    return " | ".join(parts)


def _default_notify(parent_cid: str, message: str) -> dict[str, Any]:
    org_bus = _load_script_module("org_bus")

    fn = org_bus.send_conversation_message
    try:
        params = inspect.signature(fn).parameters
        if "timeout" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            return fn(parent_cid, message, timeout=5.0)
    except (TypeError, ValueError):
        pass
    try:
        return fn(parent_cid, message, timeout=5.0)
    except TypeError:
        return fn(parent_cid, message)


_NON_COMPLETE_STATUSES: frozenset[str] = frozenset({
    "unavailable",
    "error",
    "offline",
    "timeout",
    "invalid_response",
    "unknown",
    "skipped",
    "rate_limited",
    "budget_exhausted",
})

_FINAL_STATUSES_NO_JEV: frozenset[str] = frozenset({
    "pass",
    "ok",
    "fail",
    "mismatch",
})

_DONE_AUDIT_TIMEOUT_S: float = 3.0
_STALE_LOCK_SECONDS: float = 30.0
_DEDUP_LOCKS_GUARD = threading.Lock()
_DEDUP_KEY_LOCKS: dict[str, threading.Lock] = {}


def _get_dedup_key_lock(key_str: str) -> threading.Lock:
    with _DEDUP_LOCKS_GUARD:
        lock = _DEDUP_KEY_LOCKS.get(key_str)
        if lock is None:
            lock = threading.Lock()
            _DEDUP_KEY_LOCKS[key_str] = lock
        return lock


@contextmanager
def _dedup_file_lock(ops_dir: Path, timeout_s: float = 1.0) -> Iterator[None]:
    """Best-effort cross-process lockfile for `done_audit_dedup.jsonl` read/write."""
    lock_path = ops_dir / ".done_audit_dedup.lock"
    acquired = False
    deadline = time.monotonic() + timeout_s
    try:
        ops_dir.mkdir(parents=True, exist_ok=True)
        while time.monotonic() < deadline:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, str(os.getpid()).encode("ascii", errors="ignore"))
                finally:
                    os.close(fd)
                acquired = True
                break
            except FileExistsError:
                try:
                    age = time.time() - lock_path.stat().st_mtime
                    if age > _STALE_LOCK_SECONDS:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    continue
                time.sleep(0.01)
            except OSError as exc:
                print(f"[post_tool_use] dedup lock open error: {exc}", file=sys.stderr)
                break
    except OSError as exc:
        print(f"[post_tool_use] dedup lock dir error: {exc}", file=sys.stderr)
    try:
        yield
    finally:
        if acquired:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError as exc:
                print(f"[post_tool_use] dedup lock unlink error: {exc}", file=sys.stderr)


def _find_config_repo_root(done_path: Path) -> Path:
    """Walk up from `done_path.parent` for nearest `.ops` or `.git`; fall back to cwd."""
    try:
        cur = done_path.parent.resolve()
    except OSError:
        cur = done_path.parent
    root = _env.find_repo_root(cur)
    if isinstance(root, Path):
        return root
    if isinstance(root, str) and root.strip():
        return Path(root)
    return Path.cwd()


def _resolve_plugin_root() -> Path:
    try:
        config_loader = _load_script_module("config_loader")

        fn = getattr(config_loader, "resolve_plugin_root", None)
        if callable(fn):
            root = fn()
            if isinstance(root, Path):
                return root
            if isinstance(root, str) and root.strip():
                return Path(root)
    except Exception as exc:  # noqa: BLE001
        print(f"[post_tool_use] resolve_plugin_root fallback: {exc}", file=sys.stderr)
    return Path(__file__).resolve().parent.parent


def _is_done_audit_enabled(done_path: Path) -> bool:
    """Check whether `jev.enabled` is not False and `jev.live_hooks.done_audit` is True.

    Follows exact canonical precedence from `scripts/config_loader.py` (lowest -> highest):
      1. Plugin default `<plugin_root>/fractalpus.config.json`
      2. User configs (`$FRACTALPUS_USER_CONFIG` alone, or XDG then `~/.fractalpus/config.json`)
      3. Repo configs (`.ops/ORG_CONFIG.json`, `.ops/fractalpus.json`, `.ops/fractalpus.local.json`)
      4. Explicit config `$FRACTALPUS_CONFIG`

    Strict boolean validation: only actual Python `bool` values are accepted.
    """
    jev_enabled: bool | None = None
    done_audit: bool | None = None

    candidates: list[Path] = [_resolve_plugin_root() / "fractalpus.config.json"]

    user_env = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if user_env:
        candidates.append(Path(user_env))
    else:
        home = Path.home()
        candidates.extend([
            home / ".config" / "fractalpus" / "config.json",
            home / ".fractalpus" / "config.json",
        ])

    repo_root = _find_config_repo_root(done_path)
    repo_ops = repo_root / ".ops"
    candidates.extend([
        repo_ops / "ORG_CONFIG.json",
        repo_ops / "fractalpus.json",
        repo_ops / "fractalpus.local.json",
    ])

    explicit_env = os.environ.get("FRACTALPUS_CONFIG", "").strip()
    if explicit_env:
        candidates.append(Path(explicit_env))

    for cfg_path in candidates:
        data = _read_json_file(cfg_path)
        if not isinstance(data, Mapping):
            continue
        jev_raw = data.get("jev")
        if not isinstance(jev_raw, Mapping):
            continue
        if "enabled" in jev_raw:
            jev_val = jev_raw["enabled"]
            jev_enabled = jev_val if isinstance(jev_val, bool) else False
        lh_raw = jev_raw.get("live_hooks")
        if isinstance(lh_raw, Mapping) and "done_audit" in lh_raw:
            da_val = lh_raw["done_audit"]
            done_audit = da_val if isinstance(da_val, bool) else False

    if jev_enabled is False:
        return False
    return done_audit is True


def _resolve_ops_dir(
    done_path: Path,
    *,
    payload: Mapping[str, Any] | None = None,
) -> Path | None:
    """Locate nearest non-plugin `.ops` directory walking up from `done_path.parent`."""
    try:
        start = done_path.parent.resolve()
    except OSError:
        start = done_path.parent
    return _resolve_safe_ops_dir(start, payload=payload)


def _enqueue_done_audit_recheck(
    ops_dir: Path,
    *,
    done_path: Path,
    done_data: Mapping[str, Any],
    audit_result: Mapping[str, Any],
    source: str = "post_tool_use",
) -> Path | None:
    """Append a recheck queue entry and emit stderr warning on done_audit receipt mismatch."""
    claims_match = audit_result.get("claims_match_receipts")
    unit_claiming_live = audit_result.get("unit_only_claiming_live") is True
    if claims_match is not False and not unit_claiming_live:
        return None
    if _is_plugin_install_dir(ops_dir) or _is_plugin_install_dir(ops_dir.parent):
        return None

    raw_missing = audit_result.get("missing_deliverables")
    if isinstance(raw_missing, (list, tuple)):
        missing = [str(item) for item in raw_missing if str(item).strip()]
    elif raw_missing:
        missing = [str(raw_missing)]
    else:
        missing = []

    raw_reasons = audit_result.get("reasons")
    if isinstance(raw_reasons, (list, tuple)):
        reasons = [str(item) for item in raw_reasons if str(item).strip()]
    elif isinstance(raw_reasons, str) and raw_reasons.strip():
        reasons = [raw_reasons.strip()]
    else:
        reasons = []
        if claims_match is False:
            reasons.append("claims_match_receipts=False")
        if unit_claiming_live:
            reasons.append("unit_only_claiming_live=True")

    queue_path = ops_dir / "rsi" / "done_audit_recheck_queue.jsonl"
    entry = {
        "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source,
        "file": str(done_path),
        "conversation_id": str(done_data.get("conversation_id") or "").strip(),
        "slot": str(done_data.get("slot") or "").strip() or done_path.parent.name,
        "claims_match_receipts": claims_match,
        "unit_only_claiming_live": unit_claiming_live,
        "status": str(audit_result.get("status") or "mismatch").strip(),
        "missing_deliverables": missing,
        "reasons": reasons,
        "action_required": "recheck_receipts",
    }
    try:
        _env.append_jsonl_locked(queue_path, entry)
    except Exception as exc:  # noqa: BLE001
        print(f"[DONE_AUDIT_RECHECK] failed to enqueue {queue_path}: {exc}", file=sys.stderr)
        return None

    print(
        f"[DONE_AUDIT_RECHECK] slot={entry['slot']} cid={entry['conversation_id'] or 'unknown'} "
        f"claims_match_receipts={claims_match} unit_only_claiming_live={unit_claiming_live} "
        f"queued={queue_path}",
        file=sys.stderr,
    )
    return queue_path


def _compute_done_sha256(done_path: Path, done_data: dict[str, Any]) -> str:
    try:
        raw_bytes = done_path.read_bytes()
    except OSError:
        raw_bytes = json.dumps(done_data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw_bytes).hexdigest()


def _done_audit_dedup_key(
    done_path: Path,
    done_data: dict[str, Any],
) -> tuple[str, str, str, str, str]:
    """Build canonical `(logical_completion, scope, rubric, conversation_id, done_sha256)` key."""
    logical_completion = str(
        done_data.get("logical_completion")
        or done_data.get("issue")
        or done_data.get("slot")
        or done_path.parent.name
    ).strip()
    scope = str(done_data.get("scope") or done_data.get("level") or "default").strip()
    rubric = str(done_data.get("rubric") or done_data.get("rubric_version") or "default").strip()
    conversation_id = str(done_data.get("conversation_id") or "").strip()
    done_sha256 = _compute_done_sha256(done_path, done_data)
    return (logical_completion, scope, rubric, conversation_id, done_sha256)


def _load_seen_done_audit_keys(dedup_path: Path) -> set[tuple[str, str, str, str, str]]:
    seen: set[tuple[str, str, str, str, str]] = set()
    try:
        if not dedup_path.is_file():
            return seen
        for line in dedup_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(rec, Mapping):
                continue
            rec_status = str(rec.get("status") or "").strip().lower()
            if rec_status in _NON_COMPLETE_STATUSES:
                continue
            key = (
                str(rec.get("logical_completion") or "").strip(),
                str(rec.get("scope") or "default").strip(),
                str(rec.get("rubric") or "default").strip(),
                str(rec.get("conversation_id") or "").strip(),
                str(rec.get("done_sha256") or "").strip(),
            )
            if key[0]:
                seen.add(key)
    except OSError as exc:
        print(f"[post_tool_use] failed to load dedup keys: {exc}", file=sys.stderr)
        return seen
    return seen


def _record_done_audit_key(
    dedup_path: Path,
    key: tuple[str, str, str, str, str],
    status: str,
    jev_status: str = "",
) -> None:
    try:
        entry = {
            "logical_completion": key[0],
            "scope": key[1],
            "rubric": key[2],
            "conversation_id": key[3],
            "done_sha256": key[4],
            "dedup_key": "|".join(key),
            "status": status,
            "jev_status": jev_status,
            "ts": round(time.time(), 6),
        }
        _env.append_jsonl_locked(dedup_path, entry)
    except Exception as exc:  # noqa: BLE001
        print(f"[post_tool_use] failed to record dedup key: {exc}", file=sys.stderr)


def _maybe_audit_done_receipt(
    done_path: Path,
    done_data: dict[str, Any],
    *,
    timeout_s: float = _DONE_AUDIT_TIMEOUT_S,
) -> dict[str, Any] | None:
    """Optionally run `jev_gates.audit_done_receipt` when explicitly enabled (fail-open).

    Deduplicates invocations by
    `(logical_completion, scope, rubric, conversation_id, done_sha256)` persisted in
    `<ops_dir>/done_audit_dedup.jsonl`. Only clean completed results are persisted so
    transient/unavailable/error/invalid responses remain retryable. Runs bounded by
    `timeout_s` inside a daemon thread.
    """
    if not _is_done_audit_enabled(done_path):
        return None
    repo_root = _find_config_repo_root(done_path)
    ops_dir = _resolve_ops_dir(done_path)
    if ops_dir is None:
        return None
    dedup_path = ops_dir / "done_audit_dedup.jsonl"
    dedup_key_tuple = _done_audit_dedup_key(done_path, done_data)
    dedup_key_str = "|".join(dedup_key_tuple)
    parent_event_id = f"done_audit:{dedup_key_str}"

    result_box: list[dict[str, Any]] = []
    timed_out = threading.Event()

    def _run_audit() -> None:
        key_lock = _get_dedup_key_lock(dedup_key_str)
        with key_lock:
            with _dedup_file_lock(ops_dir):
                if dedup_key_tuple in _load_seen_done_audit_keys(dedup_path):
                    result_box.append({"status": "dedup_skipped", "dedup_key": dedup_key_str})
                    return

            try:
                jev_gates = _load_script_module("jev_gates")

                audit_fn = getattr(jev_gates, "audit_done_receipt", None)
                if not callable(audit_fn):
                    result_box.append({
                        "status": "unavailable",
                        "jev_status": "unavailable",
                        "error": "audit_done_receipt missing",
                        "dedup_key": dedup_key_str,
                    })
                    return

                eligible_entry: Any = None
                org_vitals_mod: Any = None
                try:
                    _ov = _load_script_module("org_vitals")

                    org_vitals_mod = _ov
                    rec_eligible = getattr(org_vitals_mod, "record_eligible_event", None)
                    if callable(rec_eligible):
                        eligible_entry = rec_eligible(
                            event_id=parent_event_id,
                            revision=1,
                            deadline_s=60.0,
                            ops_dir=ops_dir,
                            source="organic",
                            metadata={
                                "slot": dedup_key_tuple[0],
                                "conversation_id": dedup_key_tuple[3],
                                "done_sha256": dedup_key_tuple[4],
                            },
                        )
                except Exception as exc:  # noqa: BLE001
                    print(f"[post_tool_use] org_vitals eligible error: {exc}", file=sys.stderr)

                audit_kwargs: dict[str, Any] = {"live": True}
                try:
                    audit_params = inspect.signature(audit_fn).parameters
                    has_var_kw = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in audit_params.values()
                    )
                    if has_var_kw or "repo_root" in audit_params:
                        audit_kwargs["repo_root"] = str(repo_root)
                    if has_var_kw or "parent_event_id" in audit_params:
                        audit_kwargs["parent_event_id"] = parent_event_id
                except (TypeError, ValueError):
                    pass

                res = audit_fn(done_data, **audit_kwargs)
                if not isinstance(res, Mapping):
                    result_box.append({
                        "status": "invalid_response",
                        "jev_status": "invalid_response",
                        "dedup_key": dedup_key_str,
                    })
                    return

                out = dict(res)
                jev_status = str(res.get("jev_status") or "").strip().lower()
                raw_status = str(res.get("status") or "").strip().lower()
                claims_match = res.get("claims_match_receipts")

                if jev_status and jev_status != "ok":
                    canonical = jev_status
                elif raw_status and raw_status in _NON_COMPLETE_STATUSES:
                    canonical = raw_status
                elif claims_match is False:
                    if raw_status in ("fail", "failed", "mismatch", "reject", "rejected"):
                        canonical = raw_status
                    else:
                        canonical = "mismatch"
                elif raw_status:
                    canonical = raw_status
                elif jev_status == "ok":
                    if claims_match is True:
                        canonical = "pass"
                    else:
                        canonical = "invalid_response"
                else:
                    canonical = "invalid_response"

                out["status"] = canonical
                if jev_status:
                    out["jev_status"] = jev_status
                out["dedup_key"] = dedup_key_str

                needs_recheck = (
                    out.get("claims_match_receipts") is False
                    or out.get("unit_only_claiming_live") is True
                )
                recheck_ok = True
                if needs_recheck:
                    queue_path = _enqueue_done_audit_recheck(
                        ops_dir,
                        done_path=done_path,
                        done_data=done_data,
                        audit_result=out,
                        source="post_tool_use",
                    )
                    if queue_path is not None:
                        out["done_audit_recheck_queued"] = True
                        out["done_audit_recheck_queue_path"] = str(queue_path)
                    else:
                        out["done_audit_recheck_queued"] = False
                        recheck_ok = False

                should_persist = (
                    recheck_ok
                    and canonical not in _NON_COMPLETE_STATUSES
                    and (
                        jev_status == "ok"
                        or (not jev_status and raw_status in _FINAL_STATUSES_NO_JEV)
                    )
                )

                if should_persist and not timed_out.is_set():
                    with _dedup_file_lock(ops_dir):
                        _record_done_audit_key(
                            dedup_path,
                            dedup_key_tuple,
                            canonical,
                            jev_status=jev_status,
                        )
                    try:
                        if org_vitals_mod is None:
                            org_vitals_mod = _load_script_module("org_vitals")
                        witness_fn = getattr(org_vitals_mod, "record_witnessed_event", None)
                        if callable(witness_fn):
                            witness_fn(
                                parent_event_id,
                                revision=1,
                                stage="witnessed_effect",
                                deadline=(
                                    eligible_entry.get("deadline")
                                    if isinstance(eligible_entry, Mapping)
                                    else None
                                ),
                                ops_dir=ops_dir,
                                source="organic",
                                effect_witnessed=True,
                                valid_response=True,
                                metadata={"status": canonical, "jev_status": jev_status},
                            )
                    except Exception as exc:  # noqa: BLE001
                        print(f"[post_tool_use] org_vitals witnessed error: {exc}", file=sys.stderr)

                result_box.append(out)
            except Exception as exc:  # noqa: BLE001
                print(f"[post_tool_use] done_audit error: {exc}", file=sys.stderr)
                result_box.append({
                    "status": "unavailable",
                    "jev_status": "unavailable",
                    "error": str(exc),
                    "dedup_key": dedup_key_str,
                })

    thread = threading.Thread(target=_run_audit, name="done_audit_worker", daemon=True)
    thread.start()
    thread.join(timeout=max(0.0, float(timeout_s)))
    if thread.is_alive():
        timed_out.set()
        return {
            "status": "timeout",
            "jev_status": "timeout",
            "dedup_key": dedup_key_str,
        }
    if result_box:
        return result_box[0]
    return {
        "status": "unavailable",
        "jev_status": "unavailable",
        "dedup_key": dedup_key_str,
    }


def _collect_spool_refs(obj: Any, *, max_depth: int = 6) -> list[tuple[str, str]]:
    """Collect unique `(spool_sha256, spool_path)` pairs referenced inside `obj`."""
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _walk(value: Any, depth: int) -> None:
        if depth > max_depth:
            return
        if isinstance(value, str):
            for match in _SPOOL_REF_RE.finditer(value):
                spool_path = match.group(1)
                spool_sha = match.group(2).lower()
                key = (spool_sha, spool_path)
                if key not in seen:
                    seen.add(key)
                    found.append(key)
        elif isinstance(value, Mapping):
            for item in value.values():
                _walk(item, depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value:
                _walk(item, depth + 1)

    _walk(obj, 0)
    return found


def _emit_reread_spool_telemetry(
    tool_name: str,
    tool_input: Mapping[str, Any],
    *,
    cwd: str = "",
    conversation_id: str = "",
    payload: Mapping[str, Any] | None = None,
) -> int:
    """Emit `reread_spool_occurred` JSONL events when tool args reference a spool file."""
    refs = _collect_spool_refs(tool_input)
    if not refs:
        return 0
    emitted = 0
    try:
        anchor = Path(cwd) if cwd else None
        ops_dir = _resolve_safe_ops_dir(anchor, payload=payload)
        if ops_dir is None:
            return 0
        ledger_path = ops_dir / "routing_ledger.jsonl"
        now_ts = round(time.time(), 6)
        for spool_sha, spool_path in refs:
            record = {
                "event": "reread_spool_occurred",
                "spool_sha256": spool_sha,
                "spool_path": spool_path,
                "tool_name": tool_name,
                "conversation_id": conversation_id,
                "ts": now_ts,
            }
            _env.append_jsonl_locked(ledger_path, record)
            emitted += 1
    except Exception as exc:  # noqa: BLE001
        print(f"[post_tool_use] reread_spool telemetry error: {exc}", file=sys.stderr)
    return emitted


def _dispatch_optional_tool_output_filter(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Optional K2 dispatch hook for `hooks/tool_output_spooled_filter.py`.

    Invoked only for shell execution tools. Emits the compact `[SPOOL RECEIPT]`
    card as a canonical JSON envelope on stdout via `_env.emit_response(...)`
    when present. Fail-open with concise stderr diagnostics.
    """
    filter_path = Path(__file__).resolve().parent / "tool_output_spooled_filter.py"
    if not filter_path.is_file():
        return None
    try:
        tool_output_spooled_filter = _load_script_module(
            "tool_output_spooled_filter",
            directory=filter_path.parent,
        )

        handler = getattr(tool_output_spooled_filter, "handle_post_tool_use", None)
        if callable(handler):
            result = handler(payload)
            if isinstance(result, Mapping):
                card = result.get("card")
                if card:
                    card_text = str(card)
                    harness = _env.detect_harness(payload)
                    if harness in (_env.Harness.CODEX, _env.Harness.CLAUDE_CODE):
                        _env.emit_response(
                            {
                                "hookSpecificOutput": {
                                    "hookEventName": _env.EventType.POST_TOOL_USE.value,
                                    "additionalContext": card_text,
                                }
                            }
                        )
                    elif harness == _env.Harness.ANTIGRAVITY:
                        try:
                            ws_root = _resolve_workspace_root_from_payload(payload)
                            if ws_root is not None and not _is_plugin_install_dir(ws_root):
                                comp_mod = _load_script_module(
                                    "composition_reflex_hook",
                                    directory=Path(__file__).resolve().parent,
                                )
                                append_notice = getattr(comp_mod, "_append_pending_notice_locked", None)
                                if callable(append_notice):
                                    append_notice(
                                        ws_root,
                                        {
                                            "portal_id": "post-tool-use-spool-receipt",
                                            "summary": card_text,
                                            "advisory": card_text,
                                            "source": "post_tool_use_spool_filter",
                                            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                        },
                                        replace_by_key=None,
                                    )
                        except Exception:  # noqa: BLE001
                            pass
                        _env.emit_response({})
                    else:
                        _env.emit_response({"systemMessage": card_text})
                return dict(result)
    except Exception as exc:  # noqa: BLE001
        print(f"[post_tool_use] optional tool_output_spooled_filter error: {exc}", file=sys.stderr)
    return None


def handle_post_tool_use(
    payload: dict[str, Any],
    *,
    notify_fn: Callable[[str, str], Any] | None = None,
) -> bool:
    """Process a parsed PostToolUse payload.

    Returns True if a `[DONE]` notification was dispatched, False otherwise.
    """
    if not isinstance(payload, dict):
        return False

    event = _env.parse_hook_event(payload)
    tool_name = str(getattr(event, "tool_name", "") or "").strip()
    raw_input = getattr(event, "tool_input", None)
    tool_input: dict[str, Any] = dict(raw_input) if isinstance(raw_input, Mapping) else {}
    cwd = str(getattr(event, "cwd", "") or "").strip()
    conversation_id = str(getattr(event, "conversation_id", "") or "").strip()
    tool_lower = tool_name.lower()

    _emit_reread_spool_telemetry(
        tool_name,
        tool_input,
        cwd=cwd,
        conversation_id=conversation_id,
        payload=payload,
    )

    exit_code, is_error, diag_text = _extract_outcome_fields(payload)
    exit_code_int = exit_code if exit_code is not None else (1 if is_error else 0)
    has_conflict = bool(_CONFLICT_HAZARD_RE.search(diag_text))

    if tool_lower in _EDIT_TOOL_NAMES:
        if not is_error and not has_conflict:
            try:
                from hooks.guards.octopus_quality_reflex_guard import report_post_edit_advisories

                report_post_edit_advisories(payload, tool_lower, tool_input)
            except Exception as exc:
                print(f"[post_tool_use] advisory scan failed ({type(exc).__name__})", file=sys.stderr)
        target_str = _extract_target_path(tool_input)
        target_path: Path | None = None
        if target_str:
            target_path = Path(target_str)
            if not target_path.is_absolute() and cwd:
                target_path = Path(cwd) / target_path
        anchor = (
            target_path.parent
            if target_path is not None
            else (Path(cwd) if cwd else Path.cwd())
        )

        if target_path is not None and target_path.name.lower() == "done.json" and target_path.is_file():
            done_data = _read_json_file(target_path)
            if done_data is not None:
                done_sha = _compute_done_sha256(target_path, done_data)
                term_status, outcome_kind, _ = _normalize_terminal_state(done_data)
                slot = str(done_data.get("slot") or "").strip() or target_path.parent.name
                raw_summary = str(
                    done_data.get("summary")
                    or done_data.get("error")
                    or done_data.get("blocker")
                    or f"DONE.json {slot} status={term_status}"
                )
                done_cid = str(done_data.get("conversation_id") or conversation_id or "")
                _emit_merkle_receipt(
                    anchor=anchor,
                    tool_name=tool_name,
                    target_sha256=done_sha,
                    summary=raw_summary,
                    exit_code=0 if term_status in ("completed", "done") else 1,
                    cid=done_cid,
                    payload=payload,
                )
                if term_status in ("completed", "done") and outcome_kind not in ("failed", "blocked"):
                    _emit_stigmergy_signal(
                        anchor=anchor,
                        kind="attract",
                        scope=f"done/{slot}",
                        summary=f"DONE completed: {raw_summary}",
                        evidence=f"done_sha256={done_sha[:16]}",
                        author_cid=done_cid,
                        ttl_seconds=3600.0,
                        tags=("done_completed",),
                    )
                elif term_status in ("failed", "blocked", "blocked_partial") or outcome_kind in ("failed", "blocked"):
                    _emit_stigmergy_signal(
                        anchor=anchor,
                        kind="repel",
                        scope=f"done/{slot}",
                        summary=f"DONE {term_status}: {raw_summary}",
                        evidence=f"done_sha256={done_sha[:16]}",
                        author_cid=done_cid,
                        ttl_seconds=3600.0,
                        tags=(f"done_{outcome_kind or term_status}",),
                    )
                parent_cid = resolve_parent_conversation_id(target_path, done_data)
                if parent_cid:
                    audit_result: dict[str, Any] | None = None
                    try:
                        audit_result = _maybe_audit_done_receipt(
                            target_path,
                            done_data,
                            timeout_s=_DONE_AUDIT_TIMEOUT_S,
                        )
                    except Exception as exc:  # noqa: BLE001
                        print(f"[post_tool_use] audit_done_receipt error: {exc}", file=sys.stderr)
                        audit_result = None
                    message = build_done_message(
                        target_path,
                        done_data,
                        audit_result=audit_result,
                    )
                    sender = notify_fn or _default_notify
                    try:
                        sender(parent_cid, message)
                    except Exception as exc:  # noqa: BLE001
                        print(
                            f"[post_tool_use] failed to notify parent {parent_cid}: {exc}",
                            file=sys.stderr,
                        )
                        return False
                    return True
            return False

        rel_scope = (
            _relative_scope(target_path, anchor)
            if target_path is not None
            else f"tool/{tool_lower}"
        )
        edit_summary = f"{tool_name} {rel_scope}"
        target_sha = (
            _compute_file_sha256_safe(target_path, edit_summary)
            if target_path is not None
            else hashlib.sha256(edit_summary.encode("utf-8", errors="replace")).hexdigest()
        )
        _emit_merkle_receipt(
            anchor=anchor,
            tool_name=tool_name,
            target_sha256=target_sha,
            summary=edit_summary,
            exit_code=exit_code_int,
            cid=conversation_id,
            payload=payload,
        )
        if is_error or has_conflict:
            _emit_stigmergy_signal(
                anchor=anchor,
                kind="repel",
                scope=rel_scope,
                summary=f"{edit_summary} failed: {diag_text or f'exit={exit_code_int}'}",
                evidence=diag_text,
                author_cid=conversation_id,
                ttl_seconds=1800.0,
                tags=("conflict",) if has_conflict else ("edit_error",),
            )
        return False

    if tool_lower in _SHELL_TOOL_NAMES:
        ws_root = _resolve_workspace_root_from_payload(
            payload,
            fallback_path=Path(cwd) if cwd else None,
        )
        cmd = _extract_command_string(tool_input)
        cmd_scope = _derive_command_scope(cmd) if cmd else f"cmd/{tool_lower}"
        cmd_summary = cmd if cmd else f"{tool_name} exit={exit_code_int}"
        cmd_sha = hashlib.sha256(cmd_summary.encode("utf-8", errors="replace")).hexdigest()
        if ws_root is not None and not _is_plugin_install_dir(ws_root):
            _emit_merkle_receipt(
                anchor=ws_root,
                tool_name=tool_name,
                target_sha256=cmd_sha,
                summary=cmd_summary,
                exit_code=exit_code_int,
                cid=conversation_id,
                payload=payload,
            )
            if is_error or has_conflict:
                _emit_stigmergy_signal(
                    anchor=ws_root,
                    kind="repel",
                    scope=cmd_scope,
                    summary=f"command failed (exit={exit_code_int}): {cmd_summary}",
                    evidence=diag_text,
                    author_cid=conversation_id,
                    ttl_seconds=1800.0,
                    tags=("conflict",) if has_conflict else ("shell_error",),
                )
            elif exit_code == 0 or (exit_code is None and not is_error and _PR_CREATE_RE.search(cmd)):
                if _PR_CREATE_RE.search(cmd):
                    _emit_stigmergy_signal(
                        anchor=ws_root,
                        kind="attract",
                        scope="git/pr",
                        summary=f"PR created: {cmd_summary}",
                        evidence=diag_text,
                        author_cid=conversation_id,
                        ttl_seconds=3600.0,
                        tags=("pr_created",),
                    )
                elif _TEST_CMD_RE.search(cmd):
                    _emit_stigmergy_signal(
                        anchor=ws_root,
                        kind="attract",
                        scope=cmd_scope,
                        summary=f"tests green (exit=0): {cmd_summary}",
                        evidence=diag_text,
                        author_cid=conversation_id,
                        ttl_seconds=1800.0,
                        tags=("tests_green",),
                    )
        _dispatch_optional_tool_output_filter(payload)

    return False


def main() -> int:
    try:
        payload = _env.read_stdin_json()
        if not isinstance(payload, dict):
            return 0
        handle_post_tool_use(payload)
    except Exception as exc:  # noqa: BLE001
        print(f"[post_tool_use] main error: {exc}", file=sys.stderr)
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
