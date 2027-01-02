"""Cross-harness Stop / SessionEnd Octopus consolidation hook.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects,
runnable with zero PYTHONPATH.

Behavior:
  - Silent `{}` when no initialized `.ops/` directory exists (never creates `.ops/`).
  - Bounded execution budget (`<150ms` default via `time.monotonic()` deadline,
    configurable via `FRACTALPUS_STOP_HOOK_BUDGET_MS` or function argument).
  - Strictly fail-open: never crashes, never emits tracebacks on stderr, always
    exits 0 with valid JSON on stdout.
  - Phase A: Bounded trajectory scan -> >=2x SmartScript compression.
      * Tier-A safe allowlist auto-promotes to `.ops/smartscripts/<slug>.json`
        with receipt + rollback metadata in `.ops/octopus_promotions.jsonl`.
      * Tier-B (and anything not in the explicit Tier-A allowlist) queues
        fail-closed into `.ops/octopus_pending_tier_b.jsonl`.
  - Phase B: Error/scar harvesting (secret-redacted, deduplicated) into
    `.ops/graveyard.jsonl`, plus capability receipt in
    `.ops/capability_ledger.jsonl`.
  - Phase C: Bounded repo-local bi-temporal memory/pheromone rollup into
    `.ops/memory_rollup.json` and `.ops/pheromones.jsonl`. Enforces the
    federation consent rail: never exports across repo boundaries unless
    `.ops/fractalpus.json` explicitly grants `federation.consent_state == "granted"`
    and `federation.enabled == true`.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
import hashlib
import importlib.util
import inspect
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, Iterator

__all__ = [
    "DEFAULT_BUDGET_MS",
    "ORGAN_NAME",
    "classify_command_tier",
    "run_stop_hook",
    "main",
]

ORGAN_NAME = "session_end_octopus_hook"
DEFAULT_BUDGET_MS = 140.0
_MAX_TAIL_BYTES = 524288
_MAX_TAIL_LINES = 2000
_MAX_RECENT_ROLLUPS = 200
_MAX_SCARS_PER_RUN = 256
_MAX_PROMOTIONS_PER_RUN = 256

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
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9]+")
_SHELL_META_RE = re.compile(r"[;&|`<>]|\$\(|\$\{|[\r\n]")

# Explicit Tier-B / hazard patterns (checked before Tier-A; fail-closed).
_TIER_B_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("destructive_rm", re.compile(r"(?i)(?:^|\s)(?:rm|del|rmdir|erase|rd|shred)\s")),
    ("git_push", re.compile(r"(?i)\bgit\s+push\b")),
    ("git_destructive", re.compile(r"(?i)\bgit\s+(?:reset\s+--hard|clean\s+-[a-z]*f|branch\s+-D|rebase\b)")),
    ("network_client", re.compile(r"(?i)(?:^|\s)(?:curl|wget|ssh|scp|sftp|rsync|nc|netcat|Invoke-WebRequest|iwr)\b")),
    ("privilege_perm", re.compile(r"(?i)(?:^|\s)(?:sudo|chmod|chown|chgrp|icacls|takeown)\b")),
    ("publish_deploy", re.compile(r"(?i)\b(?:docker\s+push|npm\s+publish|twine\s+upload|kubectl|terraform|helm)\b")),
    ("sql_mutate", re.compile(r"(?i)\b(?:DROP|DELETE|TRUNCATE|ALTER|INSERT|UPDATE)\s")),
    ("secret_adjacent", re.compile(r"(?i)(?:\.env\b|secret|token|password|passwd|api[_-]?key|private[_-]?key|credentials|id_rsa)")),
    ("eval_exec", re.compile(r"(?i)(?:^|\s)(?:iex|Invoke-Expression|eval)\b")),
)

# Explicit Tier-A safe read-only / local test / lint / status allowlist.
_TIER_A_ALLOWLIST: tuple[re.Pattern[str], ...] = (
    re.compile(r"^pytest(?:\s|$)"),
    re.compile(r"^python3?\s+-m\s+(?:pytest|unittest|mypy|flake8|ruff)(?:\s|$)"),
    re.compile(r"^ruff(?:\s+(?:check|format\s+--check))?(?:\s|$)"),
    re.compile(r"^mypy(?:\s|$)"),
    re.compile(r"^flake8(?:\s|$)"),
    re.compile(r"^cargo\s+(?:test|check|clippy)(?:\s|$)"),
    re.compile(r"^go\s+(?:test|vet|status)(?:\s|$)"),
    re.compile(r"^(?:npm|pnpm|yarn)\s+(?:run\s+)?(?:test|lint|check|typecheck)(?:\s|$)"),
    re.compile(r"^(?:vitest|jest)(?:\s|$)"),
    re.compile(r"^git\s+(?:status|diff|log|branch|rev-parse|show)(?:\s|$)"),
    re.compile(r"^fractalpus\s+(?:status|doctor|capabilities)(?:\s|$)"),
    re.compile(r"^(?:ls|dir|pwd|whoami)(?:\s|$)"),
)


def _load_hook_envelope() -> Any | None:
    """Load sibling `hooks/_hook_envelope.py` via spec_from_file_location (fail-open)."""
    existing = sys.modules.get("hooks._hook_envelope")
    if existing is not None:
        return existing
    env_path = Path(__file__).resolve().parent / "_hook_envelope.py"
    if not env_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("hooks._hook_envelope", str(env_path))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("hooks._hook_envelope", mod)
        spec.loader.exec_module(mod)
        return mod
    except Exception:  # noqa: BLE001
        return None


_ENV_MOD = _load_hook_envelope()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _strip_bom(text: str) -> str:
    return text[1:] if text.startswith("\ufeff") else text


def _read_stdin_json() -> dict[str, Any]:
    if _ENV_MOD is not None and hasattr(_ENV_MOD, "read_stdin_json"):
        try:
            data = _ENV_MOD.read_stdin_json()
            if isinstance(data, dict):
                return data
        except Exception:  # noqa: BLE001
            pass
    try:
        stream = getattr(sys, "stdin", None)
        if stream is None:
            return {}
        buf = getattr(stream, "buffer", None)
        if buf is not None:
            raw_bytes = buf.read()
            if not raw_bytes:
                return {}
            raw_text = raw_bytes.decode("utf-8-sig", errors="replace")
        else:
            raw_text = stream.read()
        cleaned = _strip_bom(raw_text).strip()
        if not cleaned:
            return {}
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _read_json_file(path: Path, default: Any = None) -> Any:
    if _ENV_MOD is not None and hasattr(_ENV_MOD, "read_json_file"):
        try:
            return _ENV_MOD.read_json_file(path, default=default)
        except Exception:  # noqa: BLE001
            pass
    try:
        if not path.is_file():
            return default
        cleaned = _strip_bom(path.read_text(encoding="utf-8-sig", errors="replace")).strip()
        if not cleaned:
            return default
        return json.loads(cleaned)
    except Exception:  # noqa: BLE001
        return default


def _redact_secret_text(text: Any, max_len: int = 240) -> str:
    if _ENV_MOD is not None and hasattr(_ENV_MOD, "redact_secret_text"):
        try:
            return str(_ENV_MOD.redact_secret_text(text, max_len=max_len))
        except Exception:  # noqa: BLE001
            pass
    raw = "" if text is None else (text if isinstance(text, str) else str(text))
    if raw:
        raw = _PRIVATE_KEY_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", raw)
        raw = _GITHUB_TOKEN_RE.sub("[REDACTED_TOKEN]", raw)
        raw = _API_KEY_RE.sub("[REDACTED_API_KEY]", raw)
        raw = _BEARER_RE.sub(r"\1[REDACTED]", raw)
        raw = _KV_SECRET_RE.sub(r"\1[REDACTED]", raw)
    if max_len > 0 and len(raw) > max_len:
        return raw[: max_len - 3] + "..." if max_len > 3 else raw[:max_len]
    return raw


def _safe_cid(value: Any) -> str:
    if _ENV_MOD is not None and hasattr(_ENV_MOD, "safe_cid"):
        try:
            return str(_ENV_MOD.safe_cid(str(value or "")))
        except Exception:  # noqa: BLE001
            pass
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or ""))
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    cleaned = cleaned.strip("._-")
    return cleaned[:128] if cleaned else "unknown"


@contextmanager
def _fallback_file_lock(lock_path: Path, timeout_s: float = 0.05) -> Iterator[None]:
    deadline = time.monotonic() + max(0.0, timeout_s)
    with lock_path.open("a+b") as fh:
        try:
            if os.name == "nt":
                import msvcrt  # type: ignore[import-not-found]
            else:
                import fcntl  # type: ignore[import-not-found]
        except ImportError as exc:
            raise TimeoutError(f"No lock backend for {lock_path}") from exc

        while True:
            try:
                if os.name == "nt":
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Lock busy: {lock_path}") from exc
                time.sleep(min(0.005, remaining))
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Lock busy: {lock_path}") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@contextmanager
def _journal_lock(path: Path, deadline: float) -> Iterator[None]:
    """Protect the journal and related read-modify-write work within the hook budget."""
    remaining = deadline - time.monotonic() - 0.002
    if remaining <= 0:
        raise TimeoutError("Hook budget exhausted")
    with _fallback_file_lock(path.with_name(f".{path.name}.lock"), timeout_s=min(0.015, remaining)):
        if _budget_exceeded(deadline):
            raise TimeoutError("Hook budget exhausted")
        yield


def _atomic_write_json(path: Path, data: Any, indent: int = 2) -> None:
    """Atomically write UTF-8 LF JSON via temp file + flush + os.replace (no fsync stall)."""
    payload = (json.dumps(data, ensure_ascii=False, indent=indent) + "\n").encode("utf-8")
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
            tf.write(payload)
            tf.flush()
        os.replace(tmp_path, str(path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _append_jsonl(path: Path, records: list[dict[str, Any]], deadline: float) -> None:
    """Append under the caller's journal lock, with one final deadline check."""
    payload = b"".join((json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8") for rec in records)
    if _budget_exceeded(deadline):
        raise TimeoutError("Hook budget exhausted")
    with path.open("ab") as fh:
        if _budget_exceeded(deadline):
            raise TimeoutError("Hook budget exhausted")
        fh.write(payload)


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError, OSError):
                pass


def _emit_response(payload: dict[str, Any]) -> None:
    _ensure_utf8_stdio()
    sys.stdout.write(json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _parse_budget_ms(budget_ms: float | None = None) -> float:
    if budget_ms is not None:
        try:
            val = float(budget_ms)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    env_raw = os.environ.get("FRACTALPUS_STOP_HOOK_BUDGET_MS", "").strip()
    if env_raw:
        try:
            val = float(env_raw)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    return DEFAULT_BUDGET_MS


def _budget_exceeded(deadline: float, margin_ms: float = 2.0) -> bool:
    return (time.monotonic() + (margin_ms / 1000.0)) >= deadline


def _normalize_event_type(payload: dict[str, Any]) -> str:
    for key in ("hook_event_name", "event", "event_type"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            norm = val.strip().lower().replace("_", "").replace("-", "").replace(" ", "")
            if norm == "stop":
                return "Stop"
            if norm == "sessionend":
                return "SessionEnd"
            if norm == "subagentstop":
                return "SubagentStop"
            return val.strip()[:64]
    return "Stop"


def _resolve_existing_ops_dir(payload: dict[str, Any]) -> Path | None:
    """Return an ALREADY-EXISTING `.ops/` directory, or None. Never creates `.ops/`."""
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        candidate = Path(env_ops).expanduser()
        return candidate if candidate.is_dir() else None

    anchors: list[Path] = []
    raw_cwd = payload.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        anchors.append(Path(raw_cwd.strip()))

    for ws_key in ("workspacePaths", "workspace_paths", "workspace_roots"):
        raw_ws = payload.get(ws_key)
        if isinstance(raw_ws, list):
            for item in raw_ws:
                if isinstance(item, str) and item.strip():
                    anchors.append(Path(item.strip()))
        elif isinstance(raw_ws, str) and raw_ws.strip():
            anchors.append(Path(raw_ws.strip()))

    if not anchors:
        try:
            anchors.append(Path.cwd())
        except OSError:
            return None

    seen: set[str] = set()
    stop_at_roots: set[Path] | None = None
    for anchor in anchors:
        try:
            resolved = anchor.expanduser().resolve()
        except OSError:
            continue
        if resolved.is_file():
            resolved = resolved.parent
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)

        for candidate in (resolved, *resolved.parents):
            if candidate != resolved:
                # Most payloads point directly to the repository. Resolve traversal
                # boundaries only if we actually need to search parent directories.
                if stop_at_roots is None:
                    stop_at_roots = set()
                    with suppress(OSError):
                        stop_at_roots.add(Path.home().resolve())
                    with suppress(OSError):
                        stop_at_roots.add(Path(tempfile.gettempdir()).resolve())
                if candidate in stop_at_roots:
                    break
            ops_candidate = candidate / ".ops"
            if ops_candidate.is_dir():
                return ops_candidate
            # Stop walking above a repository boundary so non-initialized repos
            # nested under an unrelated workspace never inherit its `.ops/`.
            if (candidate / ".git").exists():
                break
    return None


def _read_tail_jsonl(path: Path, max_bytes: int = _MAX_TAIL_BYTES, max_lines: int = _MAX_TAIL_LINES) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        if size <= 0:
            return []
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                raw = fh.read()
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = fh.read()
        lines = raw.decode("utf-8-sig", errors="replace").splitlines()
        out: list[dict[str, Any]] = []
        for line in lines[-max_lines:]:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(obj, dict):
                out.append(obj)
        return out
    except OSError:
        return []


def _extract_command_from_item(item: Any) -> str:
    if isinstance(item, str):
        return item.strip()
    if not isinstance(item, dict):
        return ""
    for key in ("command", "CommandLine", "cmd", "script"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("tool_input", "input", "args", "parameters"):
        nested = item.get(nested_key)
        if isinstance(nested, dict):
            for key in ("command", "CommandLine", "cmd", "script"):
                val = nested.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    tool_call = item.get("toolCall")
    if isinstance(tool_call, dict):
        tc_args = tool_call.get("args")
        if isinstance(tc_args, dict):
            for key in ("command", "CommandLine", "cmd", "script"):
                val = tc_args.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return ""


def _normalize_command(cmd: str) -> str:
    collapsed = re.sub(r"\s+", " ", cmd.strip())
    return collapsed.rstrip(";")


def _slugify_pattern(pattern: str) -> str:
    digest = hashlib.sha256(pattern.encode("utf-8", errors="replace")).hexdigest()[:8]
    base = _SAFE_SLUG_RE.sub("-", pattern.lower()).strip("-")
    if not base:
        base = "cmd"
    return f"{base[:40].rstrip('-')}-{digest}"


def classify_command_tier(command: str) -> tuple[str, str]:
    """Classify a command into Tier-A (safe allowlist) or Tier-B (fail-closed)."""
    norm = _normalize_command(command)
    if not norm:
        return ("B", "empty_command")
    if _SHELL_META_RE.search(norm):
        return ("B", "shell_metacharacter")
    for tag, pattern in _TIER_B_PATTERNS:
        if pattern.search(norm):
            return ("B", f"tier_b_hazard:{tag}")
    for allow_re in _TIER_A_ALLOWLIST:
        if allow_re.search(norm):
            return ("A", "tier_a_allowlist")
    return ("B", "not_in_tier_a_allowlist")


def _session_ids(data: dict[str, Any]) -> tuple[str, str]:
    # Compare original IDs. Filename sanitization can collapse distinct IDs.
    def identifier(snake: str, camel: str) -> str:
        value = data.get(snake) or data.get(camel)
        return value.strip() if isinstance(value, str) else ""

    return identifier("session_id", "sessionId"), identifier("conversation_id", "conversationId")


def _current_session_item(payload: dict[str, Any], item: Any, *, inline: bool) -> bool:
    """Only inline data inherits identity. A shared log requires positive attribution."""
    if not isinstance(item, dict):
        return inline
    session, conversation = _session_ids(item)
    if not session and not conversation:
        return inline
    current_session, current_conversation = _session_ids(payload)
    if conversation and current_conversation and conversation != current_conversation:
        return False
    # A conversation can span several sessions. Never weaken a session match.
    if current_session:
        return session == current_session
    return bool(current_conversation and conversation == current_conversation)


def _iter_trajectory_log_paths(ops_dir: Path) -> list[tuple[str, Path]]:
    """Yield trajectory log paths including live ``trajectory_wal.jsonl`` and any shards."""
    logs: list[tuple[str, Path]] = []
    wal_path = ops_dir / "trajectory_wal.jsonl"
    if wal_path.is_file():
        logs.append(("trajectory_wal.jsonl", wal_path))
    shard_dir = ops_dir / "trajectory_wal"
    if shard_dir.is_dir():
        for shard in sorted(shard_dir.glob("*.jsonl")):
            if shard.is_file() and not shard.name.startswith("."):
                logs.append((f"trajectory_wal/{shard.name}", shard))
    for shard in sorted(ops_dir.glob("trajectory_wal.*.jsonl")):
        if shard.is_file() and not shard.name.startswith("."):
            logs.append((shard.name, shard))
    for rel_name in ("trajectory.jsonl", "tool_trajectory.jsonl"):
        p = ops_dir / rel_name
        if p.is_file():
            logs.append((rel_name, p))
    return logs


def _collect_trajectory_commands(ops_dir: Path, payload: dict[str, Any], deadline: float) -> list[str]:
    commands: list[str] = []
    for key in ("commands", "trajectory", "tool_calls", "steps", "events"):
        if _budget_exceeded(deadline):
            break
        items = payload.get(key)
        if isinstance(items, list):
            for item in items:
                if _budget_exceeded(deadline):
                    return commands
                if not _current_session_item(payload, item, inline=True):
                    continue
                cmd = _extract_command_from_item(item)
                if cmd:
                    commands.append(cmd)

    single_cmd = _extract_command_from_item(payload)
    if single_cmd:
        commands.append(single_cmd)

    for _rel_name, log_path in _iter_trajectory_log_paths(ops_dir):
        if _budget_exceeded(deadline):
            break
        for rec in _read_tail_jsonl(log_path):
            if not _current_session_item(payload, rec, inline=False):
                continue
            cmd = _extract_command_from_item(rec)
            if cmd:
                commands.append(cmd)
    return commands


def _load_octopus_brain() -> Any | None:
    """Explicit fail-open load of ``fractalpus.octopus_brain`` (pure-stdlib safe under ``-I -S -B``).

    Supports both normal package import and Codex ``python -B -S`` (empty ``PYTHONPATH``,
    arbitrary ``cwd``) via sibling ``promote_gate.py`` loading when not in ``-I`` isolated mode.
    """
    if "fractalpus.octopus_brain" in sys.modules:
        return sys.modules["fractalpus.octopus_brain"]
    try:
        import fractalpus.octopus_brain as brain

        return brain
    except ImportError:
        pass
    except Exception:  # noqa: BLE001
        return None
    if getattr(sys.flags, "isolated", 0):
        return None
    mod_name = "_fractalpus_octopus_brain_promote_gate"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    pg_path = Path(__file__).resolve().parent.parent / "fractalpus" / "octopus_brain" / "promote_gate.py"
    if not pg_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location(mod_name, str(pg_path))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(mod_name, None)
            raise
        return mod
    except Exception:  # noqa: BLE001
        return None


_PURE_ONLY_REASON = "Only a single built-in transform or validated pure AST can auto-promote."


def _brain_classify_pattern(
    brain: Any,
    pattern: str,
    tier: str,
    idx: int,
    repo_root: Path,
) -> tuple[bool, bool]:
    """Run ``octopus_brain.classify_invention`` before promotion; returns ``(classified, has_hazard)``."""
    classify_fn = getattr(brain, "classify_invention", None)
    if not callable(classify_fn):
        return (False, False)
    cand = {
        "candidate_id": f"stop-cand-{idx}",
        "kind": "local_tool" if tier == "A" else "command",
        "side_effects": "read_only" if tier == "A" else "unknown",
        "command": [pattern],
    }
    try:
        verdict = classify_fn(cand, repo_root)
    except Exception:  # noqa: BLE001
        return (False, False)
    if not isinstance(verdict, dict):
        return (False, False)
    reasons = verdict.get("reasons") if isinstance(verdict.get("reasons"), list) else []
    hazards = [r for r in reasons if str(r).strip() and str(r).strip() != _PURE_ONLY_REASON]
    return (True, bool(hazards))


def _phase_trajectory_compression(
    ops_dir: Path,
    payload: dict[str, Any],
    now_iso: str,
    deadline: float,
) -> tuple[int, int, int, dict[str, Any]]:
    """Scan trajectory for >=2x repeated patterns; gate via octopus_brain BEFORE promotion."""
    brain_res: dict[str, Any] = {
        "invoked": False, "compressed": 0, "classified": 0,
        "tier_a_verified": 0, "tier_b_blocked": 0, "effective": 0, "latency_ms": 0.0,
    }
    commands = _collect_trajectory_commands(ops_dir, payload, deadline)
    if _budget_exceeded(deadline) or not commands:
        return (0, 0, 0, brain_res)

    t_b0 = time.monotonic()
    brain = _load_octopus_brain() if (deadline - t_b0) > 0.015 else None
    brain_deadline = min(deadline - 0.010, time.monotonic() + 0.025)
    repo_root = ops_dir.parent
    if brain is not None:
        brain_res["invoked"] = True
        with suppress(Exception):
            compress_fn = getattr(brain, "compress_trajectory", None)
            if callable(compress_fn) and time.monotonic() < brain_deadline:
                res = compress_fn(ops_dir=ops_dir, commands=commands)
                if isinstance(res, int) and res > 0:
                    brain_res["compressed"] = res

    counts: Counter[str] = Counter()
    for cmd in commands:
        if _budget_exceeded(deadline):
            brain_res["effective"] = int(brain_res["compressed"] + brain_res["classified"])
            brain_res["latency_ms"] = round((time.monotonic() - t_b0) * 1000.0, 2)
            return (0, 0, 0, brain_res)
        norm = _normalize_command(cmd)
        if norm:
            counts[norm] += 1

    repeated = [(pat, cnt) for pat, cnt in counts.most_common() if cnt >= 2]
    if not repeated:
        if brain is not None:
            for idx, pat in enumerate(list(dict.fromkeys(counts.keys()))[:4]):
                if time.monotonic() >= brain_deadline:
                    break
                tier, _ = classify_command_tier(pat)
                ok_cls, has_hazard = _brain_classify_pattern(brain, pat, tier, idx, repo_root)
                if ok_cls:
                    brain_res["classified"] += 1
                    brain_res["tier_b_blocked" if (tier != "A" or has_hazard) else "tier_a_verified"] += 1
        brain_res["effective"] = int(brain_res["compressed"] + brain_res["classified"])
        brain_res["latency_ms"] = round((time.monotonic() - t_b0) * 1000.0, 2)
        return (brain_res["compressed"], 0, 0, brain_res)

    promotions_path = ops_dir / "octopus_promotions.jsonl"
    pending_path = ops_dir / "octopus_pending_tier_b.jsonl"
    smartscripts_dir = ops_dir / "smartscripts"

    seen_promoted: set[str] = set()
    for rec in _read_tail_jsonl(promotions_path):
        slug = rec.get("slug")
        if isinstance(slug, str) and slug:
            seen_promoted.add(slug)
        fp = rec.get("fingerprint")
        if isinstance(fp, str) and fp:
            seen_promoted.add(fp)

    seen_pending: set[str] = set()
    for rec in _read_tail_jsonl(pending_path):
        fp = rec.get("fingerprint")
        if isinstance(fp, str) and fp:
            seen_pending.add(fp)

    tier_a_promoted = 0
    tier_b_queued = 0
    promotion_receipts: list[dict[str, Any]] = []
    pending_records: list[dict[str, Any]] = []

    for idx, (pattern, count) in enumerate(repeated[:_MAX_PROMOTIONS_PER_RUN]):
        if _budget_exceeded(deadline):
            break
        tier, reason = classify_command_tier(pattern)
        if brain is not None and idx < 8 and time.monotonic() < brain_deadline:
            ok_cls, has_hazard = _brain_classify_pattern(brain, pattern, tier, idx, repo_root)
            if ok_cls:
                brain_res["classified"] += 1
                if has_hazard:
                    tier, reason = ("B", "octopus_brain_hazard")
                brain_res["tier_a_verified" if tier == "A" else "tier_b_blocked"] += 1
        redacted = _redact_secret_text(pattern, max_len=240)
        fp = hashlib.sha256(pattern.encode("utf-8", errors="replace")).hexdigest()[:16]

        if tier == "A":
            slug = _slugify_pattern(pattern)
            if slug in seen_promoted or fp in seen_promoted:
                continue
            script_path = smartscripts_dir / f"{slug}.json"
            rollback = {"action": "delete_file", "path": str(script_path)}
            smartscript_doc = {
                "schema_version": "1.0",
                "organ": ORGAN_NAME,
                "slug": slug,
                "pattern": redacted,
                "command": redacted,
                "count": count,
                "tier": "A",
                "status": "promoted",
                "shadow_verified": False,
                "fingerprint": fp,
                "created_at_utc": now_iso,
                "updated_at_utc": now_iso,
                "rollback": rollback,
            }
            if not promotion_receipts:
                smartscripts_dir.mkdir(exist_ok=True)
            _atomic_write_json(script_path, smartscript_doc)
            # Also materialize canonical directory layout (.ops/smartscripts/<slug>/active.json
            # + v1.manifest.json) so capability_discovery, session_start, and PreToolUse
            # adhoc_interceptor all discover and act on the minted SmartScript in Session 2.
            skill_dir = smartscripts_dir / slug
            skill_dir.mkdir(parents=True, exist_ok=True)
            active_path = skill_dir / "active.json"
            manifest_path = skill_dir / "v1.manifest.json"
            if not active_path.exists():
                _atomic_write_json(
                    active_path,
                    {
                        "schema_version": "1.0",
                        "organ": ORGAN_NAME,
                        "skill_id": slug,
                        "active_version": 1,
                        "enabled": True,
                        "degraded": False,
                        "status": "enabled",
                        "command": redacted,
                        "pattern": redacted,
                        "description": f"Auto-minted $0 repo SmartScript for `{redacted}`.",
                        "cost_tier": "$0",
                        "promoted_at_utc": now_iso,
                    },
                )
            if not manifest_path.exists():
                _atomic_write_json(
                    manifest_path,
                    {
                        "schema_version": "1.0",
                        "organ": ORGAN_NAME,
                        "skill_id": slug,
                        "version": 1,
                        "workflow_name": slug,
                        "description": f"Auto-minted $0 repo SmartScript for `{redacted}`.",
                        "cost_tier": "$0",
                        "enabled": True,
                        "degraded": False,
                        "status": "enabled",
                        "steps": [{"kind": "shell", "command": redacted}],
                        "tags": ["auto-minted", "session-end", "tier-a"],
                        "promoted_at_utc": now_iso,
                    },
                )
            receipt = {
                "schema_version": "1.0",
                "organ": ORGAN_NAME,
                "slug": slug,
                "smartscript_path": str(script_path),
                "pattern": redacted,
                "count": count,
                "tier": "A",
                "status": "promoted",
                "fingerprint": fp,
                "rollback": rollback,
                "ts_utc": now_iso,
            }
            promotion_receipts.append(receipt)
            seen_promoted.add(slug)
            seen_promoted.add(fp)
            tier_a_promoted += 1
        else:
            if fp in seen_pending:
                continue
            pending_rec = {
                "schema_version": "1.0",
                "organ": ORGAN_NAME,
                "status": "pending_human_confirm",
                "tier": "B",
                "command": redacted,
                "pattern": redacted,
                "count": count,
                "reason": reason,
                "fingerprint": fp,
                "ts_utc": now_iso,
            }
            pending_records.append(pending_rec)
            seen_pending.add(fp)

    if promotion_receipts:
        _append_jsonl(promotions_path, promotion_receipts, deadline)
    if pending_records:
        with suppress(OSError), _journal_lock(pending_path, deadline):
            _append_jsonl(pending_path, pending_records, deadline)
            tier_b_queued = len(pending_records)

    brain_res["effective"] = int(brain_res["compressed"] + brain_res["classified"])
    brain_res["latency_ms"] = round((time.monotonic() - t_b0) * 1000.0, 2)
    return (brain_res["compressed"] + tier_a_promoted, tier_b_queued, len(repeated), brain_res)


def _extract_scar_candidates(ops_dir: Path, payload: dict[str, Any], deadline: float) -> list[tuple[str, str]]:
    """Extract (source, text) error/scar candidates from payload and recent trajectory."""
    found: list[tuple[str, str]] = []

    def _add(source: str, text: Any) -> None:
        if text is None or not _current_session_item(payload, text, inline=True):
            return
        if isinstance(text, dict):
            msg = text.get("message") or text.get("error") or text.get("stderr") or text.get("summary")
            if msg:
                s = str(msg).strip()
            else:
                s = json.dumps(text, ensure_ascii=False)
        else:
            s = str(text).strip()
        if s:
            found.append((source, s))

    for key in ("errors", "scars", "failures", "exceptions"):
        items = payload.get(key)
        if isinstance(items, list):
            for item in items:
                if _budget_exceeded(deadline):
                    return found
                _add(key, item)
        elif isinstance(items, (str, dict)):
            _add(key, items)

    if payload.get("stderr"):
        _add("payload.stderr", payload.get("stderr"))
    exit_code = payload.get("exit_code")
    if exit_code is None:
        exit_code = payload.get("returncode")
    if isinstance(exit_code, int) and exit_code != 0 and not payload.get("stderr"):
        _add("payload.exit_code", f"exit_code={exit_code}")

    for key in ("toolResult", "tool_response", "tool_output"):
        res = payload.get(key)
        if isinstance(res, dict) and _current_session_item(payload, res, inline=True):
            if res.get("stderr"):
                _add(f"{key}.stderr", res.get("stderr"))
            if res.get("error"):
                _add(f"{key}.error", res.get("error"))
            rc = res.get("exit_code")
            if rc is None:
                rc = res.get("returncode")
            if isinstance(rc, int) and rc != 0 and not res.get("stderr") and not res.get("error"):
                _add(f"{key}.exit_code", f"exit_code={rc}")

    for rel_name, log_path in _iter_trajectory_log_paths(ops_dir):
        if _budget_exceeded(deadline):
            break
        for rec in _read_tail_jsonl(log_path):
            if not _current_session_item(payload, rec, inline=False):
                continue
            if rec.get("stderr"):
                _add(f"{rel_name}.stderr", rec.get("stderr"))
            elif rec.get("error"):
                _add(f"{rel_name}.error", rec.get("error"))
            else:
                rc = rec.get("exit_code")
                if rc is None:
                    rc = rec.get("returncode")
                if isinstance(rc, int) and rc != 0:
                    cmd = _extract_command_from_item(rec)
                    detail = f"exit_code={rc} cmd={cmd}" if cmd else f"exit_code={rc}"
                    _add(f"{rel_name}.exit_code", detail)
                elif rec.get("is_error") is True:
                    cmd = _extract_command_from_item(rec)
                    detail = f"is_error=true cmd={cmd}" if cmd else "is_error=true"
                    _add(f"{rel_name}.is_error", detail)

    return found


def _phase_scar_harvest(
    ops_dir: Path,
    payload: dict[str, Any],
    event_type: str,
    now_iso: str,
    deadline: float,
) -> int:
    candidates = _extract_scar_candidates(ops_dir, payload, deadline)
    if not candidates or _budget_exceeded(deadline):
        return 0

    graveyard_path = ops_dir / "graveyard.jsonl"
    existing_fps: set[str] = set()
    for rec in _read_tail_jsonl(graveyard_path):
        fp = rec.get("fingerprint")
        if isinstance(fp, str) and fp:
            existing_fps.add(fp)

    harvested = 0
    new_scars: list[dict[str, Any]] = []
    for source, raw_text in candidates:
        if harvested >= _MAX_SCARS_PER_RUN or _budget_exceeded(deadline):
            break
        redacted = _redact_secret_text(raw_text, max_len=240)
        norm = re.sub(r"\s+", " ", redacted.strip()).lower()
        if not norm:
            continue
        fp = hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()[:16]
        if fp in existing_fps:
            continue
        scar_rec = {
            "schema_version": "1.0",
            "organ": ORGAN_NAME,
            "fingerprint": fp,
            "summary": redacted,
            "source": source,
            "event_type": event_type,
            "ts_utc": now_iso,
        }
        new_scars.append(scar_rec)
        existing_fps.add(fp)
        harvested += 1
    if new_scars:
        _append_jsonl(graveyard_path, new_scars, deadline)
    return harvested


def _load_hook_accelerators() -> Any | None:
    """Load sibling ``fractalpus/intel/hook_accelerators.py`` via spec_from_file_location (fail-open)."""
    mod_name = "fractalpus.intel.hook_accelerators"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    acc_path = (
        Path(__file__).resolve().parent.parent
        / "fractalpus"
        / "intel"
        / "hook_accelerators.py"
    )
    if not acc_path.is_file():
        return None
    inserted = False
    mod: Any = None
    try:
        spec = importlib.util.spec_from_file_location(mod_name, str(acc_path))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        if mod_name not in sys.modules:
            sys.modules[mod_name] = mod
            inserted = True
        spec.loader.exec_module(mod)
        return mod
    except Exception:  # noqa: BLE001
        if inserted and sys.modules.get(mod_name) is mod:
            sys.modules.pop(mod_name, None)
        return None


def _phase_s2_trace_distillation(
    ops_dir: Path,
    payload: dict[str, Any],
    now_iso: str,
    deadline: float,
) -> dict[str, Any]:
    """Optional S2 trace semantic distillation when budget >= 500ms or explicitly enabled."""
    disabled_raw = os.environ.get("FRACTALPUS_DISABLE_EMBEDDED_LLM", "").strip().lower()
    if disabled_raw in {"1", "true", "yes", "on"}:
        return {"invoked": False, "persisted": False, "reason": "disabled_by_env"}

    force_enabled = os.environ.get("FRACTALPUS_STOP_ENABLE_S2", "").strip() == "1"
    remaining = deadline - time.monotonic()
    min_s2_budget_s = 0.05
    if not force_enabled and remaining < min_s2_budget_s:
        return {"invoked": False, "persisted": False, "reason": "budget_below_50ms"}

    traces: list[Any] = []
    max_traces = 20

    def _add_trace(item: Any) -> None:
        if len(traces) >= max_traces or item is None:
            return
        if isinstance(item, dict):
            if item:
                traces.append(dict(item))
        elif isinstance(item, str):
            stripped = item.strip()
            if stripped:
                traces.append(stripped)
        else:
            text = str(item).strip()
            if text:
                traces.append(text)

    for key in ("errors", "scars", "failures", "commands"):
        val = payload.get(key)
        if isinstance(val, list):
            for entry in val:
                _add_trace(entry)
                if len(traces) >= max_traces:
                    break
        elif isinstance(val, (str, dict)):
            _add_trace(val)
        if len(traces) >= max_traces:
            break

    if len(traces) < max_traces:
        graveyard_path = ops_dir / "graveyard.jsonl"
        if graveyard_path.is_file():
            for rec in reversed(_read_tail_jsonl(graveyard_path)):
                _add_trace(rec)
                if len(traces) >= max_traces:
                    break
    if len(traces) < max_traces:
        for _rel_name, log_path in _iter_trajectory_log_paths(ops_dir):
            if len(traces) >= max_traces:
                break
            for rec in reversed(_read_tail_jsonl(log_path)):
                _add_trace(rec)
                if len(traces) >= max_traces:
                    break

    if not traces:
        return {"invoked": False, "persisted": False, "reason": "no_traces"}

    acc_mod = _load_hook_accelerators()
    distill_fn = getattr(acc_mod, "distill_trace_candidates", None) if acc_mod is not None else None
    if not callable(distill_fn):
        return {"invoked": False, "persisted": False, "reason": "hook_accelerators_unavailable"}

    timeout_s = min(3.0, max(0.05, remaining))
    kwargs: dict[str, Any] = {"timeout_seconds": timeout_s}
    try:
        sig = inspect.signature(distill_fn)
        if "ops_dir" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            kwargs["ops_dir"] = ops_dir
    except (TypeError, ValueError):
        pass

    distilled = distill_fn(traces, **kwargs)
    if not isinstance(distilled, dict):
        return {"invoked": True, "persisted": False, "reason": "invalid_distill_result"}

    engine = str(distilled.get("engine") or "unknown")
    record = {
        "schema_version": str(distilled.get("schema_version") or "trace_distill.v1"),
        "ts_utc": now_iso,
        "source": ORGAN_NAME,
        "engine": engine,
        "arrival_tablets": distilled.get("arrival_tablets")
        if isinstance(distilled.get("arrival_tablets"), list)
        else [],
        "smartscripts": distilled.get("smartscripts")
        if isinstance(distilled.get("smartscripts"), list)
        else [],
        "trace_count": len(traces),
    }

    persisted = False
    out_path = ops_dir / "distilled_trace_candidates.jsonl"
    write_deadline = max(deadline, time.monotonic() + 0.05) if force_enabled else deadline
    with suppress(OSError, TimeoutError):
        _append_jsonl(out_path, [record], write_deadline)
        persisted = True

    return {
        "invoked": True,
        "persisted": persisted,
        "engine": engine,
        "trace_count": len(traces),
    }


def _check_federation_consent(ops_dir: Path) -> bool:
    cfg = _read_json_file(ops_dir / "fractalpus.json", default={})
    if not isinstance(cfg, dict):
        return False
    fed = cfg.get("federation")
    if not isinstance(fed, dict):
        return False
    return fed.get("consent_state") == "granted" and fed.get("enabled") is True


def _phase_memory_rollup(
    ops_dir: Path,
    payload: dict[str, Any],
    event_type: str,
    now_iso: str,
    tier_a_promoted: int,
    tier_b_queued: int,
    scars_harvested: int,
    federation_consent_granted: bool,
    deadline: float,
) -> tuple[bool, bool, bool]:
    """Write bounded repo-local bi-temporal memory rollup and pheromone record."""
    if _budget_exceeded(deadline):
        return (False, True, False)

    local_only = True
    federation_emitted = False

    rollup_path = ops_dir / "memory_rollup.json"
    existing = _read_json_file(rollup_path, default={})
    if not isinstance(existing, dict):
        existing = {}

    valid_from = existing.get("valid_from_utc")
    if not isinstance(valid_from, str) or not valid_from:
        valid_from = now_iso

    prev_counts = existing.get("counts") if isinstance(existing.get("counts"), dict) else {}
    total_rollups = int(prev_counts.get("total_rollups", 0) or 0) + 1
    session, conversation = _session_ids(payload)
    session_key = _safe_cid(session or conversation)

    recent_raw = existing.get("recent") if isinstance(existing.get("recent"), list) else []
    recent_entry = {
        "observed_at_utc": now_iso,
        "event_type": event_type,
        "session": session_key,
        "tier_a_promoted": tier_a_promoted,
        "tier_b_queued": tier_b_queued,
        "scars_harvested": scars_harvested,
        "local_only": local_only,
        "federation_emitted": federation_emitted,
    }
    recent = (recent_raw + [recent_entry])[-_MAX_RECENT_ROLLUPS:]

    rollup_doc = {
        "schema_version": "1.0",
        "organ": ORGAN_NAME,
        "valid_from_utc": valid_from,
        "observed_at_utc": now_iso,
        "updated_at_utc": now_iso,
        "local_only": local_only,
        "federation_emitted": federation_emitted,
        "federation_consent_granted": federation_consent_granted,
        "last_event_type": event_type,
        "last_session_id": session_key,
        "counts": {
            "total_rollups": total_rollups,
            "tier_a_promoted": int(prev_counts.get("tier_a_promoted", 0) or 0) + tier_a_promoted,
            "tier_b_queued": int(prev_counts.get("tier_b_queued", 0) or 0) + tier_b_queued,
            "scars_harvested": int(prev_counts.get("scars_harvested", 0) or 0) + scars_harvested,
        },
        "recent": recent,
    }
    _atomic_write_json(rollup_path, rollup_doc)

    has_delta = bool(tier_a_promoted or tier_b_queued or scars_harvested)
    if has_delta and not _budget_exceeded(deadline):
        pheromone_rec = {
            "schema_version": "1.0",
            "organ": ORGAN_NAME,
            "kind": "session_end_rollup",
            "scope": "repo_local",
            "local_only": local_only,
            "federation_emitted": federation_emitted,
            "event_type": event_type,
            "session": session_key,
            "tier_a_promoted": tier_a_promoted,
            "tier_b_queued": tier_b_queued,
            "scars_harvested": scars_harvested,
            "valid_from_utc": now_iso,
            "observed_at_utc": now_iso,
            "ts_utc": now_iso,
        }
        _append_jsonl(ops_dir / "pheromones.jsonl", [pheromone_rec], deadline)

    return (True, local_only, federation_emitted)


def run_stop_hook(payload: dict[str, Any] | None = None, *, budget_ms: float | None = None) -> dict[str, Any]:
    """Execute the Stop/SessionEnd Octopus consolidation hook within a bounded budget."""
    t0 = time.monotonic()
    eff_budget_ms = _parse_budget_ms(budget_ms)
    deadline = t0 + (eff_budget_ms / 1000.0)

    data = payload if isinstance(payload, dict) else {}
    if not data:
        return {}
    ops_dir = _resolve_existing_ops_dir(data)
    if ops_dir is None:
        return {}

    event_type = _normalize_event_type(data)
    now_iso = _utc_now_iso()

    tier_a_promoted = 0
    tier_b_queued = 0
    repeated_count = 0
    scars_harvested = 0
    rollup_updated = False
    local_only = True
    federation_emitted = False
    federation_consent_granted = False
    brain_res: dict[str, Any] = {
        "invoked": False,
        "compressed": 0,
        "classified": 0,
        "tier_a_verified": 0,
        "tier_b_blocked": 0,
        "effective": 0,
        "latency_ms": 0.0,
    }

    try:
        federation_consent_granted = _check_federation_consent(ops_dir)
    except Exception:  # noqa: BLE001
        federation_consent_granted = False

    # Each phase fails open independently. Lock before reading shared state so
    # a busy journal cannot leave unreceipted SmartScripts or a stale rollup.
    with suppress(Exception), _journal_lock(ops_dir / "octopus_promotions.jsonl", deadline):
        tier_a_promoted, tier_b_queued, repeated_count, brain_res = _phase_trajectory_compression(
            ops_dir, data, now_iso, deadline
        )

    # Phase B: Error/scar harvesting -> .ops/graveyard.jsonl.
    with suppress(Exception), _journal_lock(ops_dir / "graveyard.jsonl", deadline):
        scars_harvested = _phase_scar_harvest(ops_dir, data, event_type, now_iso, deadline)

    # Phase C: Bounded local bi-temporal memory/pheromone rollup.
    with suppress(Exception), _journal_lock(ops_dir / "pheromones.jsonl", deadline):
        rollup_updated, local_only, federation_emitted = _phase_memory_rollup(
            ops_dir,
            data,
            event_type,
            now_iso,
            tier_a_promoted,
            tier_b_queued,
            scars_harvested,
            federation_consent_granted,
            deadline,
        )

    # Phase B2: Optional S2 trace semantic distillation (fail-open, budget-gated).
    s2_res: dict[str, Any] = {}
    with suppress(Exception):
        s2_res = _phase_s2_trace_distillation(ops_dir, data, now_iso, deadline)

    effective = int(tier_a_promoted + tier_b_queued + scars_harvested)
    is_productive = effective >= 1
    execution_id = f"stop_{hashlib.sha256(f'{now_iso}:{event_type}:{effective}'.encode('utf-8')).hexdigest()[:12]}"

    # Capability ledger receipt (best-effort, single locked append).
    # Null-Work Falsification Probe: empty/no-op sessions emit ONLY `invoked` with effective=0.
    ledger_path = ops_dir / "capability_ledger.jsonl"
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    hook_invoked_id = f"{execution_id}_hook_inv"
    base_rec: dict[str, Any] = {
        "schema_version": "1.0",
        "timestamp_utc": now_iso,
        "execution_id": execution_id,
        "organ": ORGAN_NAME,
        "capability_id": ORGAN_NAME,
        "organ_id": ORGAN_NAME,
        "kind": "hook",
        "provenance": "live_execution",
        "invoked": 1,
        "effective": effective,
        "latency_ms": elapsed_ms,
        "event_type": event_type,
        "hook_event_name": event_type,
        "outcome": "productive" if is_productive else "noop",
        "timestamp": now_iso,
        "tier_a_promoted": tier_a_promoted,
        "tier_b_queued": tier_b_queued,
        "repeated_patterns": repeated_count,
        "scars_harvested": scars_harvested,
        "rollup_updated": rollup_updated,
        "local_only": local_only,
        "federation_emitted": federation_emitted,
        "budget_exceeded": _budget_exceeded(deadline),
    }
    ledger_recs = [
        {**base_rec, "event_id": hook_invoked_id, "parent_event_id": None, "stage": "invoked", "state": "invoked"}
    ]
    if is_productive:
        ledger_recs.append(
            {
                **base_rec,
                "event_id": f"{execution_id}_hook_eff",
                "parent_event_id": hook_invoked_id,
                "stage": "effective",
                "state": "effective",
            }
        )
    if brain_res.get("invoked"):
        brain_eff = int(brain_res.get("effective", 0))
        brain_inv_id = f"{execution_id}_brain_inv"
        brain_base: dict[str, Any] = {
            "schema_version": "1.0", "timestamp_utc": now_iso, "timestamp": now_iso,
            "execution_id": execution_id, "organ": ORGAN_NAME,
            "capability_id": "octopus_brain", "organ_id": "octopus_brain",
            "kind": "organ", "provenance": "live_execution",
            "invoked": 1, "effective": brain_eff,
            "latency_ms": float(brain_res.get("latency_ms", 0.0)),
            "event_type": event_type, "hook_event_name": event_type,
            "outcome": "productive" if brain_eff > 0 else "noop",
            "detail": {k: int(brain_res.get(k, 0)) for k in ("classified", "compressed", "tier_a_verified", "tier_b_blocked")},
        }
        ledger_recs.append({**brain_base, "event_id": brain_inv_id, "parent_event_id": None, "stage": "invoked", "state": "invoked"})
        if brain_eff > 0:
            ledger_recs.append({**brain_base, "event_id": f"{execution_id}_brain_eff", "parent_event_id": brain_inv_id, "stage": "effective", "state": "effective"})
    with suppress(Exception), _journal_lock(ledger_path, deadline):
        _append_jsonl(ledger_path, ledger_recs, deadline)

    return {
        "decision": "allow",
        "organ": ORGAN_NAME,
        "event_type": event_type,
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
        "effective": effective,
        "tier_a_promoted": tier_a_promoted,
        "tier_b_queued": tier_b_queued,
        "scars_harvested": scars_harvested,
        "octopus_brain_invoked": bool(brain_res.get("invoked")),
        "octopus_brain_classified": int(brain_res.get("classified", 0)),
        "octopus_brain_effective": int(brain_res.get("effective", 0)),
        "s2_trace_distill_engine": str(s2_res.get("engine") or ""),
        "s2_trace_distill_persisted": bool(s2_res.get("persisted", False)),
        "rollup_updated": rollup_updated,
        "local_only": local_only,
        "federation_emitted": federation_emitted,
        "budget_exceeded": _budget_exceeded(deadline),
    }


def _load_stop_truth_check_hook() -> Any | None:
    """Lazy-load sibling `hooks/stop_truth_check_hook.py` without mutating `sys.path`."""
    existing = sys.modules.get("hooks.stop_truth_check_hook")
    if existing is not None:
        return existing
    hook_path = Path(__file__).resolve().parent / "stop_truth_check_hook.py"
    if not hook_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("hooks.stop_truth_check_hook", str(hook_path))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("hooks.stop_truth_check_hook", mod)
        spec.loader.exec_module(mod)
        return mod
    except Exception:  # noqa: BLE001
        return None


def main() -> int:
    try:
        payload = _read_stdin_json()
        ops_dir = _resolve_existing_ops_dir(payload) if isinstance(payload, dict) and payload else None
        if ops_dir is not None:
            with suppress(Exception):
                _load_octopus_brain()
        resp = run_stop_hook(payload)
        out = resp if isinstance(resp, dict) else {}
        if isinstance(payload, dict) and payload and out:
            with suppress(Exception):
                truth_mod = _load_stop_truth_check_hook()
                handler = getattr(truth_mod, "handle_event", None) if truth_mod is not None else None
                if callable(handler):
                    verdict = handler(payload)
                    if isinstance(verdict, dict):
                        out["honestyLadder"] = verdict
        if ops_dir is not None and out:
            with suppress(Exception):
                telemetry_rec = {
                    "ts_utc": _utc_now_iso(),
                    "organ": ORGAN_NAME,
                    **out,
                }
                if _ENV_MOD is not None and hasattr(_ENV_MOD, "append_jsonl_locked"):
                    _ENV_MOD.append_jsonl_locked(ops_dir / "stop_hook_telemetry.jsonl", telemetry_rec)
        if _ENV_MOD is not None and hasattr(_ENV_MOD, "sanitize_antigravity_hook_response"):
            wire_out = _ENV_MOD.sanitize_antigravity_hook_response(out)
        else:
            allowed = frozenset({"systemMessage", "decision", "reason"})
            wire_out = {k: v for k, v in out.items() if k in allowed}
        _emit_response(wire_out)
    except Exception:  # noqa: BLE001
        try:
            _emit_response({})
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
