"""Anti-AdHoc SmartScript & CLI Organ Interceptor Engine.

Pure Python 3.10+ stdlib ``<2ms`` shell command interceptor that redirects
brittle ad-hoc shell/Python/PowerShell quote-soup to healthy compiled
SmartScripts or canonical Fractalpus CLI/MCP organs.

Design invariants:
- Pure Python 3.10+ stdlib ONLY (zero subprocesses, zero heavy imports).
- Stat-mtime cached SmartScript health index and ``.ops/fractalpus.json`` mode
  resolution.
- Strictly fail-open: missing/disabled/degraded SmartScripts, explicit bypass
  flags/env/payload, or any internal exception always allow execution.
- Zero disk writes on normal non-matching allowed commands.
- Atomic single-line JSONL accounting to ``.ops/capability_ledger.jsonl`` with
  built-in secret redaction.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

__all__ = [
    "VALID_MODES",
    "SmartScriptHealth",
    "SmartScriptHealthCache",
    "InterceptionRule",
    "InterceptionDecision",
    "clear_health_cache",
    "get_smartscript_health",
    "strip_quoted_message_args",
    "evaluate_shell_command",
    "INTERCEPTION_RULES",
]

VALID_MODES: frozenset[str] = frozenset({"enforce", "advisory", "off"})
_TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})

_LOCK_MAX_RETRIES = 25
_LOCK_RETRY_SLEEP_S = 0.005

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "REDACTED"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{16,}"), "REDACTED"),
    (re.compile(r"\bghp_[A-Za-z0-9]{16,}"), "REDACTED"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"), "REDACTED"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}"), "REDACTED"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1REDACTED"),
    (re.compile(r"(?i)\b(AWS_SECRET(?:_ACCESS_KEY)?\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:_TOKEN|_KEY|_SECRET)\s*=\s*)[^\s'\"]+"), r"\1REDACTED"),
    (re.compile(r"(?i)\b(password\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|_)(?:token|key|secret|password|passwd|auth|authorization|api_key|apikey|access_key|aws_secret)$"
)


def _redact_text(text: str) -> str:
    if not text:
        return text
    result = text
    for pat, repl in _SECRET_PATTERNS:
        result = pat.sub(repl, result)
    return result


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _redact_text(obj)
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k) and isinstance(v, str) and v:
                out[k] = "REDACTED"
            else:
                out[k] = _redact_obj(v)
        return out
    if isinstance(obj, list):
        return [_redact_obj(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_redact_obj(item) for item in obj)
    return obj


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _is_permission_error(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        if exc.errno in {errno.EPERM, errno.EACCES}:
            return True
        if getattr(exc, "winerror", None) == 5:
            return True
    return False


def _atomic_append_jsonl(path: Path, payload: dict[str, Any]) -> bool:
    """Fast, zero-heavy-import atomic single-line JSONL append."""
    line_bytes = (
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str) + "\n"
    ).encode("utf-8")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a+b") as fh:
            if os.name == "nt":
                import msvcrt

                locked = False
                for _ in range(_LOCK_MAX_RETRIES):
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        time.sleep(_LOCK_RETRY_SLEEP_S)
                if not locked:
                    return False
                try:
                    fh.seek(0, os.SEEK_END)
                    fh.write(line_bytes)
                    fh.flush()
                finally:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    fh.seek(0, os.SEEK_END)
                    fh.write(line_bytes)
                    fh.flush()
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return True
    except OSError as exc:
        if _is_permission_error(exc):
            return False
        return False
    except Exception:
        return False


def _emit_ledger_event(
    ops_dir: Path,
    *,
    capability_id: str,
    kind: str,
    state: str,
    detail: dict[str, Any],
) -> None:
    record: dict[str, Any] = {
        "schema_version": "1.0",
        "timestamp_utc": _utc_now_iso(),
        "event_id": uuid.uuid4().hex,
        "execution_id": "",
        "parent_event_id": None,
        "capability_id": str(capability_id),
        "kind": str(kind),
        "state": str(state),
        "provenance": "live_execution",
        "detail": _redact_obj(detail),
    }
    _atomic_append_jsonl(ops_dir / "capability_ledger.jsonl", record)


# ---------------------------------------------------------------------------
# 1. SmartScript Health Index with Stat-Mtime Cache
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SmartScriptHealth:
    skill_id: str
    active_version: int | None
    enabled: bool
    degraded: bool
    rollback_disabled: bool
    health_state: str
    is_healthy: bool
    reason: str


_VERSION_NUM_RE = re.compile(r"^v?([1-9]\d*)$")


def _parse_version_num(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if raw >= 1 else None
    if isinstance(raw, str):
        m = _VERSION_NUM_RE.match(raw.strip())
        if m:
            return int(m.group(1))
    return None


class SmartScriptHealthCache:
    """Stat-mtime cached reader for SmartScript health and interceptor config."""

    def __init__(self) -> None:
        # Maps resolved path str -> ((mtime_ns, size), parsed_json_or_None)
        self._json_cache: dict[str, tuple[tuple[int, int], Any]] = {}

    def clear(self) -> None:
        self._json_cache.clear()

    def _read_json_cached(self, path: Path) -> tuple[bool, Any]:
        """Return ``(exists_and_valid, parsed_data)`` using ``(path, mtime_ns, size)``."""
        try:
            st = os.stat(path)
        except OSError:
            self._json_cache.pop(str(path), None)
            return False, None

        key = str(path)
        sig = (st.st_mtime_ns, st.st_size)
        cached = self._json_cache.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1] is not None, cached[1]

        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError):
            self._json_cache[key] = (sig, None)
            return False, None

        self._json_cache[key] = (sig, data)
        return True, data

    def get_mode_from_config(self, ops_dir: Path | str) -> str | None:
        """Read ``smartscripts.adhoc_interceptor.mode`` from ``<ops_dir>/fractalpus.json``."""
        cfg_path = Path(ops_dir) / "fractalpus.json"
        ok, data = self._read_json_cached(cfg_path)
        if not ok or not isinstance(data, dict):
            return None
        sm = data.get("smartscripts")
        if not isinstance(sm, dict):
            return None
        cfg = sm.get("adhoc_interceptor")
        if not isinstance(cfg, dict):
            return None
        mode = cfg.get("mode")
        if isinstance(mode, str):
            norm = mode.strip().lower()
            if norm in VALID_MODES:
                return norm
        return None

    def get_health(self, skill_id: str, ops_dir: Path | str) -> SmartScriptHealth:
        """Verify SmartScript health against capability_index.json, active.json, and manifest."""
        sm_dir = Path(ops_dir) / "smartscripts"
        index_path = sm_dir / "capability_index.json"
        ok_idx, idx_data = self._read_json_cached(index_path)
        if not ok_idx or not isinstance(idx_data, dict):
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=None,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="missing",
                is_healthy=False,
                reason="capability_index.json missing or invalid",
            )

        skills = idx_data.get("skills")
        if not isinstance(skills, list):
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=None,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="missing",
                is_healthy=False,
                reason="capability_index.json skills list missing or invalid",
            )

        idx_entry: dict[str, Any] | None = None
        for item in skills:
            if isinstance(item, dict) and item.get("skill_id") == skill_id:
                idx_entry = item
                break

        if idx_entry is None:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=None,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="missing",
                is_healthy=False,
                reason=f"skill '{skill_id}' not found in capability_index.json",
            )

        idx_health_state = str(idx_entry.get("health_state") or "unknown").strip().lower()
        idx_version_raw = idx_entry.get("active_version")
        idx_version = _parse_version_num(idx_version_raw)

        skill_dir = sm_dir / skill_id
        active_path = skill_dir / "active.json"
        ok_active, active_data = self._read_json_cached(active_path)
        if not ok_active or not isinstance(active_data, dict):
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=idx_version,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="missing_active",
                is_healthy=False,
                reason="active.json missing or invalid",
            )

        ver_raw = active_data.get("active_version", active_data.get("version"))
        active_version = _parse_version_num(ver_raw)
        if active_version is None:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=None,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="invalid_active",
                is_healthy=False,
                reason="active.json missing valid active_version",
            )

        if idx_version is not None and idx_version != active_version:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="version_mismatch",
                is_healthy=False,
                reason=f"active_version mismatch (index={idx_version}, active.json={active_version})",
            )

        manifest_path = skill_dir / f"v{active_version}.manifest.json"
        ok_manifest, manifest_data = self._read_json_cached(manifest_path)
        if not ok_manifest or not isinstance(manifest_data, dict):
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=False,
                degraded=True,
                rollback_disabled=False,
                health_state="missing_manifest",
                is_healthy=False,
                reason=f"v{active_version}.manifest.json missing or invalid",
            )

        enabled = manifest_data.get("enabled") is True
        degraded = manifest_data.get("degraded") is True
        rollback_disabled = manifest_data.get("rollback_disabled") is True
        manifest_health_raw = manifest_data.get("health_state")
        manifest_health = (
            str(manifest_health_raw).strip().lower()
            if isinstance(manifest_health_raw, str) and manifest_health_raw.strip()
            else None
        )

        effective_health_state = manifest_health or idx_health_state

        if not enabled:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=enabled,
                degraded=degraded,
                rollback_disabled=rollback_disabled,
                health_state=effective_health_state,
                is_healthy=False,
                reason="manifest enabled is not True",
            )
        if degraded:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=enabled,
                degraded=degraded,
                rollback_disabled=rollback_disabled,
                health_state="degraded",
                is_healthy=False,
                reason="manifest degraded is True",
            )
        if rollback_disabled:
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=enabled,
                degraded=degraded,
                rollback_disabled=rollback_disabled,
                health_state="rollback_disabled",
                is_healthy=False,
                reason="manifest rollback_disabled is True",
            )
        if idx_health_state != "healthy":
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=enabled,
                degraded=degraded,
                rollback_disabled=rollback_disabled,
                health_state=idx_health_state,
                is_healthy=False,
                reason=f"capability_index health_state is '{idx_health_state}'",
            )
        if manifest_health is not None and manifest_health != "healthy":
            return SmartScriptHealth(
                skill_id=skill_id,
                active_version=active_version,
                enabled=enabled,
                degraded=degraded,
                rollback_disabled=rollback_disabled,
                health_state=manifest_health,
                is_healthy=False,
                reason=f"manifest health_state is '{manifest_health}'",
            )

        return SmartScriptHealth(
            skill_id=skill_id,
            active_version=active_version,
            enabled=True,
            degraded=False,
            rollback_disabled=False,
            health_state="healthy",
            is_healthy=True,
            reason="healthy",
        )


_DEFAULT_HEALTH_CACHE = SmartScriptHealthCache()


def clear_health_cache() -> None:
    """Clear the module-level SmartScript health & config stat cache."""
    _DEFAULT_HEALTH_CACHE.clear()


def get_smartscript_health(skill_id: str, ops_dir: Path | str) -> SmartScriptHealth:
    """Return cached ``SmartScriptHealth`` for ``skill_id`` under ``ops_dir``."""
    return _DEFAULT_HEALTH_CACHE.get_health(skill_id, ops_dir)


# ---------------------------------------------------------------------------
# 2. Fast Pre-Filter & Pattern Helpers
# ---------------------------------------------------------------------------

# Strip quoted values for commit/PR/issue message flags so message text never
# triggers false positives.
_QUOTED_MSG_FLAG_RE = re.compile(
    r"""(?x)
    (?P<flag>(?:^|[\s;|&])(?:--message|--body|--title|--notes|--description|-m|-b|-t|-F))
    (?P<sep>\s*=\s*|\s+)
    (?P<val>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')
    """
)


def strip_quoted_message_args(command: str) -> str:
    """Replace quoted commit/PR/issue message argument values with empty quotes."""
    return _QUOTED_MSG_FLAG_RE.sub(r'\g<flag>\g<sep>""', command)


# Bypass markers in command text.
_BYPASS_CMD_RE = re.compile(
    r"(?:--allow-adhoc\b|#\s*allow-adhoc\b|#\s*fractalpus:allow-adhoc\b)",
    re.IGNORECASE,
)

# Already-canonical Fractalpus invocations.
_CANONICAL_FRACTALPUS_RE = re.compile(
    r"""(?ix)
    ^\s*
    (?:(?:[A-Z_][A-Z0-9_]*=[^\s]+\s+)*)?
    (?:(?:python3?|py)\s+-m\s+)?
    fractalpus\s+
    (?:
        evolve\s+smartscripts\s+run\b
        | status\b
        | architect\b
        | board\b
        | memory\b
        | bus\s+(?:directory|inbox)\b
    )
    """
)

# Simple everyday single-command allowlist (no chaining, no inline -c, no loops).
_CHAIN_OR_LOOP_RE = re.compile(
    r"(?:&&|\|\||;|\||\n|\b(?:for|foreach|while|until|ForEach-Object)\b|-(?:c|Command)\b)",
    re.IGNORECASE,
)
_SIMPLE_EVERYDAY_CMD_RE = re.compile(
    r"""(?ix)
    ^\s*
    (?:
        git|pytest|cargo|blood|godot|ls|dir|cat|rg|mkdir|cp|mv|rm|echo|pwd
    )
    (?:\s|$)
    """
)
_SIMPLE_PS_READ_RE = re.compile(
    r"^\s*(?:Get-ChildItem|Get-Content)\b",
    re.IGNORECASE,
)
_SENSITIVE_OPS_PATHS_RE = re.compile(
    r"(?:\.ops[/\\](?:shifts|graveyard|memory)|DONE\.json|CURRENT\.md|MISSION\.json|pcp_card|harvested_scars)",
    re.IGNORECASE,
)
_SIMPLE_PYTHON_SCRIPT_RE = re.compile(
    r"^\s*(?:python3?|py)\s+(?!-c\b)[^\s;&|]+\.py(?:\s|$)",
    re.IGNORECASE,
)

# Common building-block regexes for rules
_INLINE_INTERPRETER_RE = re.compile(
    r"(?i)\b(?:python3?|py)\s+-c\b|\b(?:powershell|pwsh)\s+(?:-c|-Command)\b|\bForEach-Object\b|\bsubprocess\b"
)
_LOOP_RE = re.compile(r"(?i)\b(?:for|foreach|ForEach-Object|while|until)\b")
_SLEEP_RE = re.compile(r"(?i)\b(?:sleep|Start-Sleep|time\.sleep)\b")
_CHAIN_SEP_RE = re.compile(r"(?:&&|;|\n|\|)")

# Rule 1: merge-closeout
_GH_PR_MERGE_RE = re.compile(r"(?i)\bgh\s+pr\s+merge\b")
_PR_MERGE_INLINE_RE = re.compile(
    r"""(?i)\b(?:gh(?:\s+|['"]\s*,\s*['"])pr(?:\s+|['"]\s*,\s*['"])merge|pr(?:\s+|['"]\s*,\s*['"])merge)\b"""
)
_MERGE_CLOSEOUT_COMPANION_RE = re.compile(
    r"(?i)(?:\bgit\s+worktree\s+(?:remove|prune)\b|\bgit\s+pull\b|\bgh\s+issue\s+close\b|\bgit\s+branch\s+-[dD]\b|\bbus\s+retire\b)"
)
_MERGE_CLOSEOUT_INLINE_COMPANION_RE = re.compile(
    r"(?i)(?:\bworktree\b|\bissue\s+close\b|\bbranch\s+-[dD]\b|\bbus\s+retire\b)"
)

# Rule 2: retire-and-prune
_BUS_RETIRE_RE = re.compile(r"(?i)\bbus\s+retire\b")
_WORKTREE_PRUNE_RE = re.compile(r"(?i)\b(?:git\s+)?worktree\s+(?:remove|prune)\b")
_RETIRE_WORD_RE = re.compile(r"(?i)\bretire\b")
_PRUNE_OR_BRANCH_RE = re.compile(
    r"(?i)(?:\bworktree\s+(?:remove|prune)\b|\bbranch\s+-[dD]\b)"
)

# Rule 3: seed-epic-tree
_GH_ISSUE_CREATE_RE = re.compile(r"(?i)\bgh\s+issue\s+create\b")
_SUB_ISSUE_HINT_RE = re.compile(r"(?i)\b(?:sub_issues|addSubIssue|sub-issue|epic)\b")

# Rule 4: pre-pr-verify
_ANTI_THEATER_RE = re.compile(r"(?i)\banti_theater(?:_guard)?\b")
_PUBLIC_HYGIENE_RE = re.compile(r"(?i)\b(?:check_)?public_hygiene\b")
_PYTEST_RE = re.compile(r"(?i)\bpytest\b")
_LINT_VERIFY_RE = re.compile(r"(?i)\b(?:ruff|mypy|flake8|pre[-_]pr)\b")

# Rule 5: ci-unblock
_GH_CI_VIEW_RE = re.compile(r"(?i)\bgh\s+(?:run\s+view|pr\s+checks|run\s+list)\b")
_GH_RUN_RERUN_RE = re.compile(r"(?i)\bgh\s+run\s+rerun\b")

# Rule 6: shift-rotate
_SHIFT_MUTATE_RE = re.compile(
    r"(?i)(?:\.ops[/\\]shifts|SHIFT_HANDOFF|pcp_card\.json)"
)
_SHIFT_WRITE_OP_RE = re.compile(
    r"(?i)(?:\bjson\.dump\b|\bwrite_text\b|\bSet-Content\b|\bOut-File\b|\bConvertTo-Json\b|open\s*\([^)]*['\"][wa])"
)
_BUS_LAUNCH_OR_RETIRE_RE = re.compile(r"(?i)\bbus\s+(?:launch|retire)\b")

# Rule 7: fractalpus-status
_PYTHON_INLINE_RE = re.compile(r"(?i)\b(?:python3?|py)\s+-c\b")
_PY_READ_STATUS_RE = re.compile(
    r"(?i)(?:\bjson\.loads?\b|\bread_text\b|\bopen\s*\()"
)
_STATUS_ARTIFACT_RE = re.compile(
    r"(?i)(?:\.ops[/\\]shifts|\bshifts\b|CURRENT\.md|MISSION\.json|DONE\.json|pcp_card)"
)
_PS_STATUS_INSPECT_RE = re.compile(
    r"(?i)(?:Get-Content\b.*(?:shifts|DONE\.json|CURRENT\.md|MISSION\.json|pcp_card).*ConvertFrom-Json|\b(?:Get-ChildItem|gci)\s+[^\s]*\.ops[/\\]shifts)"
)
_POLL_STATUS_TARGET_RE = re.compile(r"(?i)(?:DONE\.json|\.ops[/\\]shifts)")

# Rule 8: fractalpus-architect-scan
_ARCH_SCAN_TOOL_RE = re.compile(
    r"(?i)(?:\bast\.parse\b|Measure-Object\s+-Line|\bwc\s+-l\b|\bos\.walk\b|\brglob\s*\()"
)
_ARCH_SCAN_INTENT_RE = re.compile(
    r"(?i)(?:\bast\.parse\b|Measure-Object\s+-Line|\bwc\s+-l\b|\bmonolith|\bgod[-_ ]?file|\bloc\b|\blines\b|\bimport|\bsymbol|\bcoupling|\*\.py)"
)

# Rule 9: fractalpus-memory-query
_MEMORY_PATH_RE = re.compile(
    r"(?i)(?:\.ops[/\\](?:graveyard|memory)|harvested_scars)"
)
_MEMORY_SCAN_CMD_RE = re.compile(
    r"(?i)(?:\b(?:python3?|py)\s+-c\b|\b(?:powershell|pwsh)\s+(?:-c|-Command)\b|\bGet-Content\b|\bSelect-String\b|\bGet-ChildItem\b)"
)


def _match_merge_closeout(stripped: str, _raw: str) -> bool:
    if _GH_PR_MERGE_RE.search(stripped) and _CHAIN_SEP_RE.search(stripped):
        if _MERGE_CLOSEOUT_COMPANION_RE.search(stripped):
            return True
    if _INLINE_INTERPRETER_RE.search(stripped) and _PR_MERGE_INLINE_RE.search(stripped):
        if _MERGE_CLOSEOUT_INLINE_COMPANION_RE.search(stripped):
            return True
    return False


def _match_retire_and_prune(stripped: str, _raw: str) -> bool:
    if _BUS_RETIRE_RE.search(stripped) and _WORKTREE_PRUNE_RE.search(stripped):
        return True
    if (_INLINE_INTERPRETER_RE.search(stripped) or _LOOP_RE.search(stripped)) and _RETIRE_WORD_RE.search(stripped):
        if _PRUNE_OR_BRANCH_RE.search(stripped):
            return True
    return False


def _match_seed_epic_tree(stripped: str, _raw: str) -> bool:
    matches = _GH_ISSUE_CREATE_RE.findall(stripped)
    if len(matches) >= 2:
        return True
    if matches:
        if _LOOP_RE.search(stripped):
            return True
        if _INLINE_INTERPRETER_RE.search(stripped) and _SUB_ISSUE_HINT_RE.search(stripped):
            return True
    return False


def _match_pre_pr_verify(stripped: str, _raw: str) -> bool:
    has_theater = bool(_ANTI_THEATER_RE.search(stripped))
    has_hygiene = bool(_PUBLIC_HYGIENE_RE.search(stripped))
    has_pytest = bool(_PYTEST_RE.search(stripped))
    has_lint = bool(_LINT_VERIFY_RE.search(stripped))

    # Multi-step chain combining 2+ verification tools (never plain pytest alone)
    if (has_theater and has_hygiene) or (has_theater and has_pytest) or (has_hygiene and has_pytest):
        return True
    if _INLINE_INTERPRETER_RE.search(stripped):
        score = int(has_theater) + int(has_hygiene) + int(has_pytest) + int(has_lint)
        if score >= 2:
            return True
    return False


def _match_ci_unblock(stripped: str, _raw: str) -> bool:
    if _GH_CI_VIEW_RE.search(stripped) and _GH_RUN_RERUN_RE.search(stripped):
        return True
    if _LOOP_RE.search(stripped) and _SLEEP_RE.search(stripped) and _GH_CI_VIEW_RE.search(stripped):
        return True
    return False


def _match_shift_rotate(stripped: str, _raw: str) -> bool:
    if not _SHIFT_MUTATE_RE.search(stripped):
        return False
    if not _BUS_LAUNCH_OR_RETIRE_RE.search(stripped):
        return False
    return bool(_INLINE_INTERPRETER_RE.search(stripped) or _SHIFT_WRITE_OP_RE.search(stripped))


def _match_fractalpus_status(stripped: str, _raw: str) -> bool:
    if _PYTHON_INLINE_RE.search(stripped) and _PY_READ_STATUS_RE.search(stripped) and _STATUS_ARTIFACT_RE.search(stripped):
        return True
    if _PS_STATUS_INSPECT_RE.search(stripped):
        return True
    if _LOOP_RE.search(stripped) and _SLEEP_RE.search(stripped) and _POLL_STATUS_TARGET_RE.search(stripped):
        return True
    return False


def _match_fractalpus_architect_scan(stripped: str, _raw: str) -> bool:
    if _MEMORY_PATH_RE.search(stripped):
        return False
    if not _ARCH_SCAN_TOOL_RE.search(stripped):
        return False
    if _INLINE_INTERPRETER_RE.search(stripped) or "Measure-Object" in stripped or "wc -l" in stripped:
        return bool(_ARCH_SCAN_INTENT_RE.search(stripped))
    return False


def _match_fractalpus_memory_query(stripped: str, _raw: str) -> bool:
    if not _MEMORY_PATH_RE.search(stripped):
        return False
    return bool(_MEMORY_SCAN_CMD_RE.search(stripped))


@dataclass(frozen=True)
class InterceptionRule:
    rule_id: str
    target_id: str
    kind: str  # "smartscript" | "cli_organ"
    replacement_command: str
    matcher: Callable[[str, str], bool]
    mcp_tool: str | None = None
    estimated_usd_saved: float = 0.0
    estimated_tokens_saved: int = 0
    estimated_ms_saved: int = 0


INTERCEPTION_RULES: tuple[InterceptionRule, ...] = (
    # SmartScript-backed rules
    InterceptionRule(
        rule_id="merge-closeout",
        target_id="merge-closeout",
        kind="smartscript",
        replacement_command="""fractalpus evolve smartscripts run merge-closeout --inputs '{"repo_root":"."}'""",
        matcher=_match_merge_closeout,
        estimated_usd_saved=0.04,
        estimated_tokens_saved=1800,
        estimated_ms_saved=4500,
    ),
    InterceptionRule(
        rule_id="retire-and-prune",
        target_id="retire-and-prune",
        kind="smartscript",
        replacement_command="""fractalpus evolve smartscripts run retire-and-prune --inputs '{"repo_root":"."}'""",
        matcher=_match_retire_and_prune,
        estimated_usd_saved=0.03,
        estimated_tokens_saved=1400,
        estimated_ms_saved=3500,
    ),
    InterceptionRule(
        rule_id="seed-epic-tree",
        target_id="seed-epic-tree",
        kind="smartscript",
        replacement_command="""fractalpus evolve smartscripts run seed-epic-tree --inputs '{"repo_root":"."}'""",
        matcher=_match_seed_epic_tree,
        estimated_usd_saved=0.05,
        estimated_tokens_saved=2200,
        estimated_ms_saved=6000,
    ),
    InterceptionRule(
        rule_id="pre-pr-verify",
        target_id="pre-pr-verify",
        kind="smartscript",
        replacement_command="""fractalpus evolve smartscripts run pre-pr-verify --inputs '{"repo_root":"."}'""",
        matcher=_match_pre_pr_verify,
        estimated_usd_saved=0.04,
        estimated_tokens_saved=1600,
        estimated_ms_saved=4000,
    ),
    InterceptionRule(
        rule_id="ci-unblock",
        target_id="ci-unblock",
        kind="smartscript",
        replacement_command="""fractalpus evolve smartscripts run ci-unblock --inputs '{"repo_root":"."}'""",
        matcher=_match_ci_unblock,
        estimated_usd_saved=0.03,
        estimated_tokens_saved=1500,
        estimated_ms_saved=5000,
    ),
    InterceptionRule(
        rule_id="shift-rotate",
        target_id="shift-rotate",
        kind="smartscript",
        replacement_command="""fractalpus evolve smartscripts run shift-rotate --inputs '{"repo_root":"."}'""",
        matcher=_match_shift_rotate,
        estimated_usd_saved=0.04,
        estimated_tokens_saved=1800,
        estimated_ms_saved=4000,
    ),
    # Canonical CLI/MCP organ rules
    InterceptionRule(
        rule_id="fractalpus-status",
        target_id="fractalpus status",
        kind="cli_organ",
        replacement_command="fractalpus status --json",
        mcp_tool="fractalpus_status",
        matcher=_match_fractalpus_status,
        estimated_usd_saved=0.02,
        estimated_tokens_saved=900,
        estimated_ms_saved=1500,
    ),
    InterceptionRule(
        rule_id="fractalpus-architect-scan",
        target_id="fractalpus architect scan",
        kind="cli_organ",
        replacement_command="fractalpus architect scan",
        mcp_tool="fractalpus_architect_scan",
        matcher=_match_fractalpus_architect_scan,
        estimated_usd_saved=0.03,
        estimated_tokens_saved=1200,
        estimated_ms_saved=2500,
    ),
    InterceptionRule(
        rule_id="fractalpus-memory-query",
        target_id="fractalpus memory query",
        kind="cli_organ",
        replacement_command='fractalpus memory query "<topic>"',
        mcp_tool="fractalpus_memory_query",
        matcher=_match_fractalpus_memory_query,
        estimated_usd_saved=0.02,
        estimated_tokens_saved=800,
        estimated_ms_saved=1200,
    ),
)


@dataclass(frozen=True)
class InterceptionDecision:
    action: str  # "allow" | "deny" | "advisory"
    matched: bool
    rule_id: str | None
    target_id: str | None
    replacement_command: str | None
    mcp_tool: str | None
    reason: str
    mode: str
    bypass_reason: str | None
    latency_ms: float


# ---------------------------------------------------------------------------
# 3. Mode Resolution, Bypass Checks & Evaluation Engine
# ---------------------------------------------------------------------------


def _is_truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in _TRUTHY_VALUES
    if isinstance(val, (int, float)):
        return val != 0
    return False


def _resolve_paths(
    ws_root: Path | str | None,
    ops_dir: Path | str | None,
) -> tuple[Path | None, Path | None]:
    root = Path(ws_root) if ws_root is not None else None
    ops = Path(ops_dir) if ops_dir is not None else (root / ".ops" if root is not None else None)
    return root, ops


def _has_fractalpus_workspace(ws_root: Path | None, ops_dir: Path | None) -> bool:
    if ops_dir is not None and ops_dir.is_dir():
        return True
    if ws_root is not None:
        if (ws_root / ".ops").is_dir() or (ws_root / "fractalpus.config.json").is_file():
            return True
    return False


def _resolve_mode(
    explicit_mode: str | None,
    env: Mapping[str, str],
    ops_dir: Path | None,
) -> str:
    if isinstance(explicit_mode, str):
        norm = explicit_mode.strip().lower()
        if norm in VALID_MODES:
            return norm
    env_mode = env.get("FRACTALPUS_ADHOC_INTERCEPTOR_MODE")
    if isinstance(env_mode, str):
        norm = env_mode.strip().lower()
        if norm in VALID_MODES:
            return norm
    if ops_dir is not None:
        cfg_mode = _DEFAULT_HEALTH_CACHE.get_mode_from_config(ops_dir)
        if cfg_mode is not None:
            return cfg_mode
    return "enforce"


def _check_explicit_bypass(
    command: str,
    env: Mapping[str, str],
    payload: Mapping[str, Any] | None,
) -> str | None:
    if _BYPASS_CMD_RE.search(command):
        return "command_bypass_flag"
    if _is_truthy(env.get("FRACTALPUS_ALLOW_ADHOC")):
        return "env_FRACTALPUS_ALLOW_ADHOC"
    if _is_truthy(env.get("FRACTALPUS_EMERGENCY_DEBUG")):
        return "env_FRACTALPUS_EMERGENCY_DEBUG"
    if isinstance(payload, Mapping):
        if _is_truthy(payload.get("allow_adhoc")):
            return "payload_allow_adhoc"
        if _is_truthy(payload.get("emergency_debug")):
            return "payload_emergency_debug"
    return None


def _is_fast_allowed(command: str) -> bool:
    if _CANONICAL_FRACTALPUS_RE.match(command):
        return True
    if not _CHAIN_OR_LOOP_RE.search(command):
        if _SIMPLE_EVERYDAY_CMD_RE.match(command):
            return True
        if _SIMPLE_PYTHON_SCRIPT_RE.match(command):
            return True
        if _SIMPLE_PS_READ_RE.match(command) and not _SENSITIVE_OPS_PATHS_RE.search(command):
            return True
    return False


def _format_redirect_reason(rule: InterceptionRule) -> str:
    mcp_part = f" (MCP: {rule.mcp_tool})" if rule.mcp_tool else ""
    return (
        f"Ad-hoc '{rule.rule_id}' intercepted; run `{rule.replacement_command}`{mcp_part}. "
        f"Bypass: add `# allow-adhoc` or set `FRACTALPUS_ALLOW_ADHOC=1`."
    )


def evaluate_shell_command(
    command: str,
    *,
    ws_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    mode: str | None = None,
    payload: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    write_ledger: bool = True,
) -> InterceptionDecision:
    """Evaluate a shell command against SmartScript & CLI organ interception rules.

    Strictly fail-open: any internal error returns ``action="allow"``.
    Zero disk writes occur on normal non-matching allowed commands.
    """
    t0 = time.perf_counter()
    try:
        active_env: Mapping[str, str] = os.environ if env is None else env
        root_path, ops_path = _resolve_paths(ws_root, ops_dir)

        if not isinstance(command, str) or not command.strip():
            eff_mode = _resolve_mode(mode, active_env, ops_path)
            return InterceptionDecision(
                action="allow",
                matched=False,
                rule_id=None,
                target_id=None,
                replacement_command=None,
                mcp_tool=None,
                reason="empty command",
                mode=eff_mode,
                bypass_reason=None,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # Fast pre-filter before any heavy matching or disk I/O
        if _is_fast_allowed(command):
            eff_mode = _resolve_mode(mode, active_env, ops_path)
            return InterceptionDecision(
                action="allow",
                matched=False,
                rule_id=None,
                target_id=None,
                replacement_command=None,
                mcp_tool=None,
                reason="fast-path allowed",
                mode=eff_mode,
                bypass_reason=None,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        eff_mode = _resolve_mode(mode, active_env, ops_path)
        if eff_mode == "off":
            return InterceptionDecision(
                action="allow",
                matched=False,
                rule_id=None,
                target_id=None,
                replacement_command=None,
                mcp_tool=None,
                reason="interceptor mode is off",
                mode="off",
                bypass_reason=None,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        stripped = strip_quoted_message_args(command)

        matched_rule: InterceptionRule | None = None
        for rule in INTERCEPTION_RULES:
            if rule.matcher(stripped, command):
                matched_rule = rule
                break

        if matched_rule is None:
            return InterceptionDecision(
                action="allow",
                matched=False,
                rule_id=None,
                target_id=None,
                replacement_command=None,
                mcp_tool=None,
                reason="no rule matched",
                mode=eff_mode,
                bypass_reason=None,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # Rule matched: check explicit bypasses first
        bypass_reason = _check_explicit_bypass(command, active_env, payload)

        # Check target availability / health (fail-open!)
        if bypass_reason is None:
            if matched_rule.kind == "smartscript":
                if ops_path is None:
                    bypass_reason = "smartscript_unhealthy: ops_dir not provided"
                else:
                    health = _DEFAULT_HEALTH_CACHE.get_health(matched_rule.target_id, ops_path)
                    if not health.is_healthy:
                        bypass_reason = f"smartscript_unhealthy: {health.reason}"
            elif matched_rule.kind == "cli_organ":
                if not _has_fractalpus_workspace(root_path, ops_path):
                    bypass_reason = "workspace_not_fractalpus"

        latency_ms = (time.perf_counter() - t0) * 1000.0
        cmd_sha = _sha256_text(command)

        if bypass_reason is not None:
            if write_ledger and ops_path is not None:
                _emit_ledger_event(
                    ops_path,
                    capability_id=matched_rule.target_id,
                    kind=matched_rule.kind,
                    state="invoked",
                    detail={
                        "interceptor": "adhoc_interceptor",
                        "action": "bypassed_fail_open",
                        "bypass_reason": bypass_reason,
                        "rule_id": matched_rule.rule_id,
                        "target_id": matched_rule.target_id,
                        "latency_ms": round(latency_ms, 4),
                        "command_sha256": cmd_sha,
                    },
                )
            return InterceptionDecision(
                action="allow",
                matched=True,
                rule_id=matched_rule.rule_id,
                target_id=matched_rule.target_id,
                replacement_command=matched_rule.replacement_command,
                mcp_tool=matched_rule.mcp_tool,
                reason=f"fail-open bypass ({bypass_reason})",
                mode=eff_mode,
                bypass_reason=bypass_reason,
                latency_ms=latency_ms,
            )

        action = "deny" if eff_mode == "enforce" else "advisory"
        reason = _format_redirect_reason(matched_rule)

        if write_ledger and ops_path is not None:
            _emit_ledger_event(
                ops_path,
                capability_id=matched_rule.target_id,
                kind=matched_rule.kind,
                state="effective",
                detail={
                    "interceptor": "adhoc_interceptor",
                    "action": "intercepted_redirect",
                    "rule_id": matched_rule.rule_id,
                    "mode": eff_mode,
                    "replacement_command": matched_rule.replacement_command,
                    "mcp_tool": matched_rule.mcp_tool,
                    "latency_ms": round(latency_ms, 4),
                    "estimated_usd_saved": matched_rule.estimated_usd_saved,
                    "estimated_tokens_saved": matched_rule.estimated_tokens_saved,
                    "estimated_ms_saved": matched_rule.estimated_ms_saved,
                    "command_sha256": cmd_sha,
                },
            )

        return InterceptionDecision(
            action=action,
            matched=True,
            rule_id=matched_rule.rule_id,
            target_id=matched_rule.target_id,
            replacement_command=matched_rule.replacement_command,
            mcp_tool=matched_rule.mcp_tool,
            reason=reason,
            mode=eff_mode,
            bypass_reason=None,
            latency_ms=latency_ms,
        )
    except Exception as exc:  # pragma: no cover - strict fail-open guard
        return InterceptionDecision(
            action="allow",
            matched=False,
            rule_id=None,
            target_id=None,
            replacement_command=None,
            mcp_tool=None,
            reason=f"fail-open internal error: {type(exc).__name__}",
            mode="enforce",
            bypass_reason=f"internal_error:{type(exc).__name__}",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
