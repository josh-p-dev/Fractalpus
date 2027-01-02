"""Cohesive pure & OS/SQLite helper cells extracted from ``fractalpus.budget.ledger``.

HYP-8C #9620 (Epic #9615, Mega-Epic M5 #8349) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.budget.ledger`` at module load time.
- Pure Python 3.10+ stdlib only (no third-party packages; uses ``datetime.timezone.utc``).
- Zero ``INVENTED_CAP`` constants.
- Strict Bucket-A public hygiene (zero usernames, host paths, credentials).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import ctypes
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import random
import sqlite3
import time
from typing import Any
import uuid

__all__ = [
    "BUSY_ERROR_CODES",
    "OPENROUTER_DEEPSEEK_V41_1214_BATCH_INPUT_USD_PER_1M",
    "OPENROUTER_DEEPSEEK_V41_1214_BATCH_OUTPUT_USD_PER_1M",
    "OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M",
    "OPENROUTER_DEEPSEEK_V41_1214_MODEL",
    "OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "UNCAPPED_BUDGET_TOKENS",
    "UNCAPPED_HIGH_WATERMARK_USD",
    "_backoff_sleep",
    "_config_requests_uncapped_budget",
    "_discover_peer_ledger_db_paths",
    "_emit_budget_capability_receipt",
    "_extract_config_budget_values",
    "_format_decimal",
    "_is_busy_error",
    "_is_pid_alive",
    "_is_uncapped_budget_value",
    "_parse_gitdir_pointer",
    "_resolve_primary_git_common_dir",
    "_rollback_quietly",
    "_to_decimal",
    "_validate_float",
    "_validate_int_non_negative",
    "_validate_non_empty_str",
    "_window_id_for",
    "estimate_hosted_jev_cost_usd",
    "estimate_openrouter_cost_usd",
    "resolve_canonical_budget_db_path",
]

BUSY_ERROR_CODES = frozenset({5, 6, 14, 261, 262, 517, 773})

TYPESAFE_STD_2027_INPUT_USD_PER_1M: float = 0.042
TYPESAFE_STD_2027_OUTPUT_USD_PER_1M: float = 0.0

OPENROUTER_DEEPSEEK_V41_1214_MODEL: str = "deepseek/deepseek-v4.1-flash-1214"
OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M: float = 0.02
OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M: float = 0.10
OPENROUTER_DEEPSEEK_V41_1214_BATCH_INPUT_USD_PER_1M: float = 0.022
OPENROUTER_DEEPSEEK_V41_1214_BATCH_OUTPUT_USD_PER_1M: float = 0.128

UNCAPPED_HIGH_WATERMARK_USD: float = 100000.0
UNCAPPED_BUDGET_TOKENS = frozenset({
    "",
    "unlimited",
    "none",
    "null",
    "uncapped",
    "inf",
    "infinity",
})


# ---------------------------------------------------------------------------
# Uncapped budget config helpers
# ---------------------------------------------------------------------------


def _is_uncapped_budget_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in UNCAPPED_BUDGET_TOKENS:
            return True
        try:
            num = float(cleaned)
        except ValueError:
            return False
        return math.isfinite(num) and num >= UNCAPPED_HIGH_WATERMARK_USD
    if isinstance(value, (int, float)):
        num = float(value)
        return math.isfinite(num) and num >= UNCAPPED_HIGH_WATERMARK_USD
    return False


def _extract_config_budget_values(data: Mapping[str, Any]) -> list[Any]:
    """Collect configured budget values from a parsed Fractalpus config mapping."""
    values: list[Any] = []
    for key in ("daily_budget_usd", "budget_usd", "cap_usd"):
        if key in data:
            values.append(data.get(key))
    budget_cfg = data.get("budget")
    if isinstance(budget_cfg, Mapping):
        for key in ("daily_budget_usd", "budget_usd", "cap_usd"):
            if key in budget_cfg:
                values.append(budget_cfg.get(key))
    embedded = data.get("embedded_llm")
    if isinstance(embedded, Mapping) and "daily_budget_usd" in embedded:
        values.append(embedded.get("daily_budget_usd"))
    jev_cfg = data.get("jev")
    if isinstance(jev_cfg, Mapping) and "daily_budget_usd" in jev_cfg:
        values.append(jev_cfg.get("daily_budget_usd"))
    return values


def _config_requests_uncapped_budget(db_path: Path) -> bool:
    """Return True unless repo config explicitly sets a low numeric budget cap."""
    try:
        resolved_db = db_path.expanduser().resolve()
    except OSError:
        resolved_db = db_path
    if resolved_db.parent.name == ".ops":
        repo_root = resolved_db.parent.parent
    else:
        repo_root = resolved_db.parent
    cfg_paths = (
        repo_root / ".ops" / "fractalpus.local.json",
        repo_root / ".ops" / "fractalpus.json",
        repo_root / "fractalpus.config.json",
    )
    for cfg_path in cfg_paths:
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, Mapping):
            continue
        values = _extract_config_budget_values(data)
        if values:
            return all(_is_uncapped_budget_value(v) for v in values)
    return True


# ---------------------------------------------------------------------------
# Cost estimation helpers
# ---------------------------------------------------------------------------


def estimate_openrouter_cost_usd(
    input_tokens: int | None,
    output_tokens: int | None = 0,
    *,
    model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    cache_hit: bool = False,
) -> float | None:
    """Estimate OpenRouter embedded LLM cost (default DeepSeek V4.1-1214 pricing)."""
    if cache_hit:
        return 0.0
    if input_tokens is None and output_tokens is None:
        return None
    in_tok = 0 if input_tokens is None else _validate_int_non_negative("input_tokens", input_tokens)
    out_tok = 0 if output_tokens is None else _validate_int_non_negative("output_tokens", output_tokens)
    is_batch = isinstance(model, str) and model.endswith(":batch")
    in_rate = (
        OPENROUTER_DEEPSEEK_V41_1214_BATCH_INPUT_USD_PER_1M
        if is_batch
        else OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M
    )
    out_rate = (
        OPENROUTER_DEEPSEEK_V41_1214_BATCH_OUTPUT_USD_PER_1M
        if is_batch
        else OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M
    )
    cost = (
        Decimal(in_tok) * Decimal(str(in_rate)) / Decimal("1000000")
        + Decimal(out_tok) * Decimal(str(out_rate)) / Decimal("1000000")
    )
    return round(float(cost), 10)


def estimate_hosted_jev_cost_usd(
    input_tokens: int | None,
    output_tokens: int | None = 0,
    *,
    cache_hit: bool = False,
) -> float | None:
    """Estimate hosted jev-1.16.0 cost under TypeSafe Std 2027 pricing."""
    if cache_hit:
        return 0.0
    if input_tokens is None and output_tokens is None:
        return None
    in_tok = 0 if input_tokens is None else _validate_int_non_negative("input_tokens", input_tokens)
    out_tok = 0 if output_tokens is None else _validate_int_non_negative("output_tokens", output_tokens)
    cost = (
        Decimal(in_tok) * Decimal(str(TYPESAFE_STD_2027_INPUT_USD_PER_1M)) / Decimal("1000000")
        + Decimal(out_tok) * Decimal(str(TYPESAFE_STD_2027_OUTPUT_USD_PER_1M)) / Decimal("1000000")
    )
    return round(float(cost), 10)


# ---------------------------------------------------------------------------
# Validation / SQLite / Decimal / OS helpers
# ---------------------------------------------------------------------------


def _is_busy_error(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg or "unable to open" in msg:
        return True
    code = getattr(exc, "sqlite_errorcode", None)
    return code in BUSY_ERROR_CODES


def _is_pid_alive(pid: int) -> bool:
    """Return True if an OS process with ``pid`` is alive (fail-safe on permission errors)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        process_query_limited_info = 0x1000
        still_active = 259
        error_access_denied = 5
        error_invalid_parameter = 87
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(process_query_limited_info, False, int(pid))
            if handle:
                try:
                    exit_code = ctypes.c_ulong()
                    if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                        return int(exit_code.value) == still_active
                    return True
                finally:
                    kernel32.CloseHandle(handle)
            err = ctypes.get_last_error()
            if err == error_access_denied:
                return True
            if err == error_invalid_parameter:
                return False
            return True
        except OSError:
            return True
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def _backoff_sleep(attempt: int) -> None:
    base = min(0.25, 0.002 * (1.35 ** min(attempt, 20)))
    time.sleep(random.uniform(0.5 * base, 1.5 * base))


def _validate_non_empty_str(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _validate_float(name: str, value: float, *, allow_zero: bool) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be a finite number")
    if allow_zero:
        if fval < 0.0:
            raise ValueError(f"{name} must be >= 0")
    else:
        if fval <= 0.0:
            raise ValueError(f"{name} must be > 0")
    return fval


def _validate_int_non_negative(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _to_decimal(name: str, value: float) -> Decimal:
    fval = _validate_float(name, value, allow_zero=True)
    return Decimal(str(fval))


def _format_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _window_id_for(now_ts: float, window_seconds: Decimal | None) -> str:
    if window_seconds is None:
        return "global"
    return f"w:{int(now_ts // float(window_seconds))}"


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        if "no transaction is active" not in str(exc).lower():
            raise


# ---------------------------------------------------------------------------
# Gitdir / canonical DB path / peer discovery / capability receipt helpers
# ---------------------------------------------------------------------------


def _parse_gitdir_pointer(git_file: Path) -> Path | None:
    """Read a git worktree ``.git`` file's ``gitdir:`` target without spawning git."""
    try:
        raw = git_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("gitdir:"):
            target = stripped[len("gitdir:") :].strip()
            if not target:
                return None
            p = Path(target)
            return p.resolve() if p.is_absolute() else (git_file.parent / p).resolve()
    return None


def _resolve_primary_git_common_dir(repo_root: Path) -> Path | None:
    """Resolve the shared ``.git`` directory for either a primary repo or a linked worktree."""
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    if dot_git.is_file():
        gitdir = _parse_gitdir_pointer(dot_git)
        if gitdir is None:
            return None
        commondir_file = gitdir / "commondir"
        if commondir_file.is_file():
            try:
                rel = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                rel = ""
            if rel:
                p = Path(rel)
                resolved = p.resolve() if p.is_absolute() else (gitdir / p).resolve()
                if resolved.is_dir():
                    return resolved
        if gitdir.parent.name == "worktrees" and gitdir.parent.parent.is_dir():
            return gitdir.parent.parent.resolve()
    return None


def resolve_canonical_budget_db_path(db_path: Path | str) -> Path:
    """Resolve a worktree ``.ops/budget_ledger.db`` path to the canonical primary repo DB."""
    raw = str(db_path)
    if raw == ":memory:" or raw.startswith("file::memory:"):
        return Path(db_path)
    p = Path(db_path)
    if p.name != "budget_ledger.db" or p.parent.name != ".ops":
        return p
    env_primary_ops = os.environ.get("FRACTALPUS_PRIMARY_OPS_DIR", "").strip()
    if env_primary_ops:
        return Path(env_primary_ops).expanduser() / p.name
    try:
        resolved = p.expanduser().resolve()
    except OSError:
        resolved = p
    if resolved.parent.name == ".ops":
        common_git = _resolve_primary_git_common_dir(resolved.parent.parent)
        if common_git is not None and common_git.name == ".git":
            return common_git.parent / ".ops" / p.name
    return p


def _discover_peer_ledger_db_paths(
    db_path: Path,
    explicit_peers: Sequence[Path | str] = (),
) -> list[Path]:
    """Discover existing canonical primary and sibling worktree budget_ledger DBs (zero subprocesses)."""
    try:
        self_resolved = db_path.expanduser().resolve()
    except OSError:
        self_resolved = db_path
    db_name = db_path.name
    candidates: list[Path] = []
    seen: set[str] = {str(self_resolved).lower()}

    def _add_candidate(path: Path) -> None:
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            return
        key = str(resolved).lower()
        if key in seen:
            return
        if resolved.is_file():
            seen.add(key)
            candidates.append(resolved)

    for peer in explicit_peers:
        _add_candidate(Path(peer))

    env_primary_ops = os.environ.get("FRACTALPUS_PRIMARY_OPS_DIR", "").strip()
    if env_primary_ops:
        _add_candidate(Path(env_primary_ops) / db_name)

    if self_resolved.parent.name == ".ops":
        repo_root = self_resolved.parent.parent
        common_git = _resolve_primary_git_common_dir(repo_root)
        if common_git is not None and common_git.name == ".git":
            primary_repo = common_git.parent
            _add_candidate(primary_repo / ".ops" / db_name)
            wt_meta_dir = common_git / "worktrees"
            if wt_meta_dir.is_dir():
                try:
                    entries = sorted(wt_meta_dir.iterdir(), key=lambda p: p.name)
                except OSError:
                    entries = []
                for wt_entry in entries:
                    gitdir_file = wt_entry / "gitdir"
                    if not gitdir_file.is_file():
                        continue
                    try:
                        raw_wt_git = gitdir_file.read_text(encoding="utf-8", errors="ignore").strip()
                    except OSError:
                        continue
                    if not raw_wt_git:
                        continue
                    wt_git_path = Path(raw_wt_git)
                    if not wt_git_path.is_absolute():
                        wt_git_path = (wt_entry / wt_git_path).resolve()
                    wt_root = wt_git_path.parent if wt_git_path.name == ".git" else wt_git_path
                    _add_candidate(wt_root / ".ops" / db_name)

    return candidates


def _emit_budget_capability_receipt(
    db_path: Path,
    *,
    action: str,
    effective: bool,
    detail: Mapping[str, Any],
) -> None:
    """Emit canonical live_execution capability ledger events for budget_ledger (fail-open)."""
    try:
        resolved_db = db_path.expanduser().resolve()
    except OSError:
        resolved_db = db_path
    if resolved_db.parent.name != ".ops":
        return
    repo_root = resolved_db.parent.parent
    if not (repo_root / ".ops").is_dir():
        return
    try:
        from fractalpus.capability_discovery import record_capability_event

        exec_id = f"budget_{uuid.uuid4().hex[:16]}"
        payload = {"organ": "budget_ledger", "action": action, **dict(detail)}
        inv = record_capability_event(
            repo_root,
            stage="invoked",
            capability_id="organ:budget_ledger",
            execution_id=exec_id,
            provenance="live_execution",
            detail=payload,
        )
        if effective:
            parent_id = inv.get("event_id") if isinstance(inv, Mapping) else None
            record_capability_event(
                repo_root,
                stage="effective",
                capability_id="organ:budget_ledger",
                execution_id=exec_id,
                parent_event_id=parent_id,
                provenance="live_execution",
                detail=payload,
            )
    except Exception:
        return
