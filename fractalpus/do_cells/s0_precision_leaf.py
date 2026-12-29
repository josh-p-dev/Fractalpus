"""S0 precision read-only leaf fast path and escape-lease manager."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_DEPOT_VERSION: str | None = None
_DEPOT_ACTIVE: bool = False
AlgebraicResult: Any = None
Comb: Any = None
ExecContext: Any = None
Invoke: Any = None
Pipe: Any = None

try:
    import smartscript_depot as _smartscript_depot
    from smartscript_depot.core.algebra import (
        AlgebraicResult,
        Comb,
        ExecContext,
        Invoke,
        Pipe,
    )

    _DEPOT_VERSION = getattr(_smartscript_depot, "__version__", None)
    _DEPOT_ACTIVE = True
except ImportError:
    _DEPOT_VERSION = None
    _DEPOT_ACTIVE = False
    AlgebraicResult = None
    Comb = None
    ExecContext = None
    Invoke = None
    Pipe = None

CELL_META: dict[str, Any] = {
    "name": "s0_precision_leaf",
    "phase": "pre_route",
    "priority": 10,
}

READ_ONLY_PREFIXES: tuple[str, ...] = (
    "read_file",
    "git status",
    "git diff",
    "git log",
    "pytest -k",
    "blood check",
    "Get-Process",
)

_SHELL_OPERATORS: tuple[str, ...] = (";", "&&", "||", "|", ">", "<", "`", "$(")

_MUTATING_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"rm|del|remove-item|"
    r"git\s+(?:push|reset|checkout|clean|commit|merge|rebase)|"
    r"--fix|--in-place|-i|"
    r"write|delete|drop"
    r")(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)


def _has_control_or_newline(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _has_shell_operator(text: str) -> bool:
    return any(op in text for op in _SHELL_OPERATORS)


def is_precision_read_only(
    intent: str, target_paths: list[str] | None = None
) -> bool:
    """Return True if intent matches an immutable read-only diagnostic leaf."""
    if not isinstance(intent, str):
        return False
    stripped = intent.strip()
    if not stripped:
        return False
    if _has_control_or_newline(stripped) or _has_shell_operator(stripped):
        return False
    if _MUTATING_PATTERN.search(stripped):
        return False

    lowered = stripped.lower()
    prefix_matched = False
    for prefix in READ_ONLY_PREFIXES:
        p_low = prefix.lower()
        if lowered == p_low or (
            lowered.startswith(p_low)
            and stripped[len(prefix) : len(prefix) + 1].isspace()
        ):
            prefix_matched = True
            break

    if not prefix_matched:
        return False

    if target_paths:
        for path in target_paths:
            if not isinstance(path, str):
                return False
            if _has_control_or_newline(path) or _has_shell_operator(path):
                return False

    return True


def _compute_cache_key(
    intent: str, target_paths: list[str] | None, dry_run: bool
) -> str:
    norm_intent = " ".join(intent.strip().lower().split())
    norm_paths = sorted(str(p) for p in (target_paths or []))
    payload = json.dumps(
        {"intent": norm_intent, "target_paths": norm_paths, "dry_run": bool(dry_run)},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _s0_parse_and_check(payload: dict[str, Any]) -> dict[str, Any]:
    """Stage 1: extract request fields, cache key, and read-only verdict."""
    request = payload["request"]
    cache = payload.get("cache")
    intent = str(request.get("intent", "") or "")
    scope = request.get("scope") if isinstance(request.get("scope"), dict) else {}
    constraints = (
        request.get("constraints") if isinstance(request.get("constraints"), dict) else {}
    )
    raw_paths = request.get("target_paths")
    if raw_paths is None:
        raw_paths = scope.get("target_paths")
    target_paths = list(raw_paths) if isinstance(raw_paths, (list, tuple)) else None
    dry_run = bool(
        request["dry_run"] if "dry_run" in request else constraints.get("dry_run", False)
    )

    key = _compute_cache_key(intent, target_paths, dry_run)
    read_only = is_precision_read_only(intent, target_paths)
    cache_hit = cache is not None and key in cache
    return {
        "cache_hit": cache_hit,
        "cache_key": key,
        "read_only": read_only,
        "cached_value": cache[key] if cache_hit else None,
    }


def _s0_build_receipt(parsed: dict[str, Any]) -> dict[str, Any] | None:
    """Stage 2: construct the S0 fast-path receipt or return None."""
    if parsed["cache_hit"]:
        return {
            "status": "s0_fast_path",
            "route": "S0_FAST_PATH",
            "cache_hit": True,
            "cache_key": parsed["cache_key"],
            "read_only": parsed["read_only"],
            "result": parsed["cached_value"],
            "tier": "S0",
            "llm_calls": 0,
            "depot_backend_active": _DEPOT_ACTIVE,
            "depot_version": _DEPOT_VERSION,
        }

    if parsed["read_only"]:
        return {
            "status": "s0_fast_path",
            "route": "S0_FAST_PATH",
            "cache_hit": False,
            "cache_key": parsed["cache_key"],
            "read_only": True,
            "leaf_class": "read_only_diagnostic",
            "tier": "S0",
            "llm_calls": 0,
            "depot_backend_active": _DEPOT_ACTIVE,
            "depot_version": _DEPOT_VERSION,
        }

    return None


def _compile_s0_pipeline() -> Comb[Any, Any] | None:
    """Pre-compile the two-stage S0 Comb pipeline once at module load."""
    if not _DEPOT_ACTIVE or Invoke is None or Pipe is None:
        return None
    stage_check = Invoke(
        kind="local",
        fn=_s0_parse_and_check,
        opaque_s0_leaf=True,
        effect_row="read_only",
        io_schema={"in": "dict", "out": "dict"},
    )
    stage_build = Invoke(
        kind="local",
        fn=_s0_build_receipt,
        opaque_s0_leaf=True,
        effect_row="read_only",
        io_schema={"in": "dict", "out": "dict_or_none"},
    )
    return stage_check >> stage_build


_S0_COMB_PIPELINE = _compile_s0_pipeline()


def try_s0_fast_path(
    request: dict[str, Any],
    *,
    cache: dict[str, Any] | None = None,
    ops_dir: Path | None = None,  # noqa: ARG001 - reserved for caller signature
) -> dict[str, Any] | None:
    """Execute zero-LLM S0 fast-path check in <5ms."""
    payload = {"request": request, "cache": cache}
    if (
        _DEPOT_ACTIVE
        and _S0_COMB_PIPELINE is not None
        and ExecContext is not None
        and AlgebraicResult is not None
    ):
        res = _S0_COMB_PIPELINE(payload, ExecContext(inputs={"cell": "s0_precision_leaf"}))
        if isinstance(res, AlgebraicResult):
            return res.value if res.ok else None
        return res

    return _s0_build_receipt(_s0_parse_and_check(payload))


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class EscapeLeaseManager:
    """Tracks consecutive no-match signatures and mints scoped 1-turn leases."""

    def __init__(self, ops_dir: Path) -> None:
        self.ops_dir = Path(ops_dir)
        self.state_path = self.ops_dir / "no_match_state.json"
        self.gaps_path = self.ops_dir / "capability_gaps.jsonl"

    def _load_state(self) -> dict[str, int]:
        if not self.state_path.exists():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): int(v) for k, v in data.items() if isinstance(v, (int, float))}

    def record_no_match(
        self,
        error_sig: str,
        intent: str,
        target_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Record a no-match failure and mint a DO_ESCAPE_LEASE on count >= 2."""
        state = self._load_state()
        count = state.get(error_sig, 0) + 1
        state[error_sig] = count
        _atomic_write_json(self.state_path, state)

        if count < 2:
            return {
                "error_sig": error_sig,
                "consecutive_count": count,
                "lease_minted": False,
                "lease": None,
            }

        now = datetime.now(timezone.utc)
        issued_utc = now.isoformat()
        expires_utc = (now + timedelta(hours=1)).isoformat()
        lease_id = f"lease_{secrets.token_hex(8)}"
        paths_list = list(target_paths) if target_paths else []

        lease: dict[str, Any] = {
            "type": "DO_ESCAPE_LEASE",
            "lease_id": lease_id,
            "token": secrets.token_urlsafe(16),
            "error_sig": error_sig,
            "intent": intent,
            "target_paths": paths_list,
            "turns": 1,
            "read_only_or_scoped": True,
            "issued_utc": issued_utc,
            "expires_utc": expires_utc,
        }

        gap_entry = {
            "event": "capability_gap",
            "error_sig": error_sig,
            "intent": intent,
            "target_paths": paths_list,
            "lease_id": lease_id,
            "consecutive_count": count,
            "timestamp_utc": issued_utc,
        }
        self.gaps_path.parent.mkdir(parents=True, exist_ok=True)
        with self.gaps_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(gap_entry, sort_keys=True) + "\n")
            fh.flush()

        return {
            "error_sig": error_sig,
            "consecutive_count": count,
            "lease_minted": True,
            "lease": lease,
        }


def handle(ctx: dict[str, Any]) -> dict[str, Any]:
    """DO cell entry point for S0 precision leaf pre-routing."""
    res = try_s0_fast_path(
        ctx,
        cache=ctx.get("cache"),
        ops_dir=ctx.get("ops_dir"),
    )
    if res is not None:
        return res
    return {"matched": False}


__all__ = [
    "CELL_META",
    "READ_ONLY_PREFIXES",
    "EscapeLeaseManager",
    "handle",
    "is_precision_read_only",
    "try_s0_fast_path",
]
