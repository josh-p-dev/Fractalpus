"""System-1 SmartScript store, guarded runtime executor, and receipt ledger.

Pure Python 3.10+ stdlib implementation providing:
- ``SmartScriptStore``: skill discovery, version resolution, manifest loading,
  and integrity-checked atomic rollback.
- ``SmartScriptExecutionReceipt``: typed execution receipt for every System-1
  hit, healed execution, or System-2 fallback.
- ``SmartScriptRuntime``: strict guarded execution pipeline (load ->
  enabled/rollback -> SHA-256 integrity -> typed input & regex validation ->
  preconditions -> template rendering & safe step execution with retries ->
  optional self-healing -> postconditions -> JSONL receipt append).
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import logging
import math
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from fractalpus.smartscripts._primitives import (
    PIC_K_MAX,
    TRACE_MAX_ABORTS,
    PolymorphicInlineCache,
    SkillCondition,
    TraceAbortTracker,
    _evaluate_condition,
    _matches_param_type,
    _strict_equal,
    _utc_now_iso,
    build_non_replay_receipt,
    classify_step_effect,
    compute_commit_point_index,
    evaluate_deopt_disposition,
)
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    refresh_capability_index,
    validate_step_safety,
)
from fractalpus.smartscripts.healer import _health_lock, _health_snapshot, _read_state_file
from fractalpus.smartscripts.recorder import (
    PROVENANCE_SYNTHETIC,
    atomic_append_jsonl,
    emit_capability_ledger_event,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

if TYPE_CHECKING:
    from fractalpus.smartscripts.healer import SelfHealingEngine

__all__ = [
    "DEFAULT_DEGRADE_AFTER",
    "STRUCTURAL_DEGRADE_THRESHOLD",
    "TRANSIENT_DEGRADE_THRESHOLD",
    "COOLING_DURATION_SECONDS",
    "HALF_OPEN_PROBE_AFTER_SECONDS",
    "FAILURE_CLASS_TRANSIENT",
    "FAILURE_CLASS_POST_COMMIT_NONFATAL",
    "FAILURE_CLASS_STRUCTURAL_DRIFT",
    "FAILURE_CLASS_EXECUTION",
    "classify_execution_failure",
    "is_half_open_probe_due",
    "SmartScriptStore",
    "SmartScriptExecutionReceipt",
    "SmartScriptRuntime",
    "update_capability_index",
    "shadow_verify_skill",
    "retire_skill",
    "get_skill_status",
]

logger = logging.getLogger(__name__)

QUARANTINE_FAILURE_THRESHOLD = 3
DEFAULT_DEGRADE_AFTER = 3
STRUCTURAL_DEGRADE_THRESHOLD = 3
TRANSIENT_DEGRADE_THRESHOLD = 5
COOLING_DURATION_SECONDS = 300.0
HALF_OPEN_PROBE_AFTER_SECONDS = 1800.0

FAILURE_CLASS_TRANSIENT = "TRANSIENT"
FAILURE_CLASS_POST_COMMIT_NONFATAL = "POST_COMMIT_NONFATAL"
FAILURE_CLASS_STRUCTURAL_DRIFT = "STRUCTURAL_DRIFT"
FAILURE_CLASS_EXECUTION = "EXECUTION_FAILURE"

_RUNNABLE_HEALTH_STATES: frozenset[str] = frozenset({"healthy", "degraded", "cooling"})
_TRANSIENT_EXIT_CODES: frozenset[int] = frozenset({124, 137})
_TRANSIENT_MARKERS: tuple[str, ...] = (
    "timeoutexpired",
    "timed out",
    "command timed out",
    "http 429",
    "http 502",
    "http 503",
    "status 429",
    "status 502",
    "status 503",
    "status code 429",
    "status code 502",
    "status code 503",
    "429 too many requests",
    "502 bad gateway",
    "503 service unavailable",
    "winerror 32",
    "being used by another process",
    "temporarily unavailable",
    "econnreset",
    "connection reset",
    "rate limit",
)
_POST_COMMIT_NONFATAL_MARKERS: tuple[str, ...] = (
    "cannot delete branch",
    "used by worktree",
    "checked out at",
    "already merged",
    "was already merged",
)
_STRUCTURAL_DRIFT_MARKERS: tuple[str, ...] = (
    "unrecognized arguments",
    "usage:",
    "no such option",
    "unknown flag",
    "unknown option",
    "ambiguous option",
    "the following arguments are required",
    "invalid choice",
    "command not found",
    "not found in registry",
    "is not recognized as an internal or external command",
    "unsupported step_kind",
    "assertion failed",
)
_TRIVIAL_NOOP_COMMANDS = frozenset({"echo", "true", "pass", ":", "nop", "noop"})

_VERSION_MANIFEST_RE = re.compile(r"^v(\d+)\.manifest\.json$")
_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_.-]*)\}\}")
_FULL_PLACEHOLDER_RE = re.compile(r"^\{\{([A-Za-z_][A-Za-z0-9_.-]*)\}\}$")


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON to ``path`` via temp file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _resolve_repo_root(store_dir: Path, repo_root: Path | str | None = None) -> Path:
    """Locate the repository from the store layout, before following store symlinks."""
    if repo_root is not None:
        return Path(repo_root)
    if store_dir.name == "smartscripts" and store_dir.parent.name == ".ops":
        return store_dir.parent.parent.resolve()
    return store_dir.resolve().parent


def _append_rsi_deopt_event(
    store_dir: Path,
    *,
    skill_id: str,
    deopt_code: str,
    failed_assertion: str,
    stderr_excerpt: str,
    falsifying_receipt: str,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Append a structured deopt bailout event to `<repo_root>/.ops/rsi/events.jsonl`."""
    root = _resolve_repo_root(store_dir, repo_root)
    events_path = root / ".ops" / "rsi" / "events.jsonl"
    idempotency_key = hashlib.sha256(
        f"{skill_id}|{deopt_code}|{failed_assertion}|{falsifying_receipt}".encode("utf-8")
    ).hexdigest()
    payload = {
        "skill_id": skill_id,
        "deopt_code": deopt_code,
        "failed_assertion": failed_assertion,
        "stderr_excerpt": stderr_excerpt[:512],
        "falsifying_receipt": falsifying_receipt,
    }
    try:
        from fractalpus.rsi.events import append_event

        return append_event(
            events_path,
            event="smartscript.deopt_bailout",
            source="fractalpus.smartscripts.runtime",
            payload=payload,
            idempotency_key=idempotency_key,
        )
    except (ImportError, TypeError, AttributeError):
        event_obj: dict[str, Any] = {
            "schema_version": "1.0",
            "event_id": f"evt-{uuid.uuid4().hex[:12]}",
            "idempotency_key": idempotency_key,
            "event": "smartscript.deopt_bailout",
            "ts_utc": _utc_now_iso(),
            "source": "fractalpus.smartscripts.runtime",
            "payload": payload,
        }
        events_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_append_jsonl(events_path, event_obj)
        return event_obj


def _has_non_skipped_live_step(step_outputs: Sequence[Any]) -> bool:
    """Return True iff at least one step output executed (non-skipped) and succeeded."""
    return any(
        isinstance(entry, dict)
        and not entry.get("skipped", False)
        and bool(entry.get("succeeded", False))
        for entry in step_outputs
    )


def _is_noop_command(argv: Sequence[str]) -> bool:
    """Recognize inert commands underneath common launchers without executing source."""
    if not argv:
        return True
    cmd = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
    if cmd in _TRIVIAL_NOOP_COMMANDS:
        return True
    args = argv[1:]
    if re.fullmatch(r"py(?:thonw?)?(?:\d+(?:\.\d+)*)?", cmd):
        for i, arg in enumerate(args):
            if arg.startswith("-c"):
                code = arg[2:] or (args[i + 1] if i + 1 < len(args) else "")
                try:
                    body = ast.parse(code).body
                except (SyntaxError, ValueError, RecursionError):
                    return False
                return all(
                    isinstance(stmt, ast.Pass)
                    or isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
                    for stmt in body
                )
            if not arg.startswith("-") or arg == "-m":
                break
        return False
    for i, arg in enumerate(args):
        if cmd == "cmd" and arg.lower() == "/c":
            code = " ".join(args[i + 1:]).strip().removeprefix("@")
        elif cmd in {"sh", "bash", "dash", "zsh", "ksh"} and re.fullmatch("-[a-zA-Z]*c", arg):
            code = args[i + 1] if i + 1 < len(args) else ""
        elif cmd in {"pwsh", "powershell"} and arg.lower() in {"-c", "-command"}:
            code = " ".join(args[i + 1:])
        else:
            continue
        # A pipeline or compound command may do work beyond the initial echo.
        code = code.strip().rstrip(";")
        if re.search(r"[;&|<>\n]", code):
            return False
        try:
            return _is_noop_command(shlex.split(code, comments=cmd != "cmd"))
        except ValueError:
            return False
    return False


def _is_trivial_noop_step(step: SmartScriptStep, params: dict[str, Any]) -> bool:
    if step.step_kind == "assertion":
        return params.get("condition") is None
    if step.step_kind in {"shell", "python_callable"}:
        action = step.action or params.get("callable_name", "")
        if str(action).strip().lower() in _TRIVIAL_NOOP_COMMANDS:
            return True
    if step.step_kind == "shell":
        raw_argv = params.get("argv")
        return _is_noop_command(raw_argv if isinstance(raw_argv, (list, tuple)) else ())
    return False


def _has_live_work(step_outputs: Sequence[dict[str, Any]]) -> bool:
    # A zero baseline is valid. Only successful nontrivial work gets this key.
    return any("baseline_tokens" in entry for entry in step_outputs)


def _parse_utc_iso(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    raw = ts.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_half_open_probe_due(
    health: Mapping[str, Any],
    *,
    now_utc: datetime | None = None,
    probe_after_seconds: float = HALF_OPEN_PROBE_AFTER_SECONDS,
) -> bool:
    """Return True when a degraded skill has waited >= 30 min for half-open auto-recovery."""
    state = str(health.get("health_state") or "").strip().lower()
    if state != "degraded" and not health.get("degraded"):
        return False
    if state in ("retired", "quarantined") or health.get("retired") or health.get("quarantined"):
        return False
    anchor = _parse_utc_iso(health.get("last_probe_utc")) or _parse_utc_iso(
        health.get("last_failure_utc")
    )
    if anchor is None:
        return False
    current = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    return (current - anchor).total_seconds() >= max(0.0, float(probe_after_seconds))


def classify_execution_failure(
    *,
    exit_code: int | None = None,
    error_message: str = "",
    stderr: str = "",
    stdout: str = "",
    outputs: Mapping[str, Any] | None = None,
    step_kind: str = "",
    skill_id: str = "",
    failed_step_index: int | None = None,
    commit_point_index: int | None = None,
) -> str:
    """Classify a step failure BEFORE mutating ``health.json``.

    Returns one of ``POST_COMMIT_NONFATAL``, ``TRANSIENT``, ``STRUCTURAL_DRIFT``,
    or ``EXECUTION_FAILURE``.
    """
    out_map = outputs if isinstance(outputs, Mapping) else {}
    out_err = str(out_map.get("error") or "")
    out_stderr = str(out_map.get("stderr") or "")
    combined_err = f"{error_message}\n{stderr}\n{out_err}\n{out_stderr}".lower()
    combined_all = f"{combined_err}\n{stdout}".lower()

    is_strictly_post_commit = (
        failed_step_index is not None
        and commit_point_index is not None
        and failed_step_index > commit_point_index
    )
    has_commit_evidence = (
        out_map.get("post_commit_nonfatal") is True
        or out_map.get("already_merged") is True
    )
    if is_strictly_post_commit and has_commit_evidence:
        if out_map.get("post_commit_nonfatal") is True or any(
            m in combined_all for m in _POST_COMMIT_NONFATAL_MARKERS
        ):
            return FAILURE_CLASS_POST_COMMIT_NONFATAL

    if exit_code in _TRANSIENT_EXIT_CODES or any(m in combined_all for m in _TRANSIENT_MARKERS):
        return FAILURE_CLASS_TRANSIENT

    if (
        exit_code in {2, 127}
        or step_kind == "assertion"
        or any(m in combined_err for m in _STRUCTURAL_DRIFT_MARKERS)
    ):
        return FAILURE_CLASS_STRUCTURAL_DRIFT

    return FAILURE_CLASS_EXECUTION


def _enqueue_canary_skill(
    store_dir: Path,
    skill_id: str,
    *,
    reason: str,
    failure_class: str,
) -> None:
    """Record a skill in ``<store_dir>/canary_queue.json`` for SmartScriptCanary."""
    queue_path = store_dir / "canary_queue.json"
    existing: dict[str, Any] = {}
    if queue_path.is_file():
        try:
            loaded = json.loads(queue_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            existing = {}
    items = existing.get("skills")
    if not isinstance(items, dict):
        items = {}
    items[skill_id] = {
        "skill_id": skill_id,
        "failure_class": failure_class,
        "reason": str(reason)[:512],
        "enqueued_utc": _utc_now_iso(),
    }
    _atomic_write_json(
        queue_path,
        {
            "schema_version": "1.0",
            "updated_utc": _utc_now_iso(),
            "skills": items,
        },
    )


def _is_valid_measured_benefit(raw: Any) -> bool:
    if not isinstance(raw, Mapping) or not raw:
        return False
    for val in raw.values():
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return False
        if not math.isfinite(float(val)) or float(val) <= 0.0:
            return False
    return True


def _dispatch_state(skill_dir: Path, version: int | None) -> tuple[str, dict[str, Any]]:
    try:
        with _health_lock(skill_dir):
            state, health, _ = _health_snapshot(skill_dir, version)
    except OSError:
        return "unavailable", {}
    return state, health


def _discover_versions(skill_path: Path) -> list[int]:
    """Return sorted version integers found in ``v<N>.manifest.json`` files."""
    versions: list[int] = []
    if not skill_path.is_dir():
        return versions
    for entry in skill_path.iterdir():
        if not entry.is_file():
            continue
        match = _VERSION_MANIFEST_RE.match(entry.name)
        if match:
            versions.append(int(match.group(1)))
    return sorted(set(versions))


def _resolve_placeholder(
    expr: str,
    inputs: dict[str, Any],
    step_outputs: list[dict[str, Any]],
) -> Any:
    """Resolve ``input_key`` or ``steps.<idx>.outputs.<nested.path>``."""
    if expr.startswith("steps."):
        parts = expr.split(".")
        if len(parts) < 4 or parts[2] != "outputs":
            raise KeyError(f"invalid step placeholder {expr!r}")
        idx_str = parts[1]
        if not idx_str.isdigit():
            raise KeyError(f"invalid step index in placeholder {expr!r}")
        idx = int(idx_str)
        if idx < 0 or idx >= len(step_outputs):
            raise IndexError(f"step index {idx} out of range for placeholder {expr!r}")
        step_entry = step_outputs[idx]
        current: Any = step_entry.get("outputs", {}) if isinstance(step_entry, dict) else {}
        for part in parts[3:]:
            if isinstance(current, dict):
                if part not in current:
                    raise KeyError(f"missing output field {part!r} in placeholder {expr!r}")
                current = current[part]
            elif isinstance(current, list):
                if not part.isdigit():
                    raise KeyError(f"invalid list index {part!r} in placeholder {expr!r}")
                list_idx = int(part)
                if list_idx < 0 or list_idx >= len(current):
                    raise IndexError(f"list index {list_idx} out of range in placeholder {expr!r}")
                current = current[list_idx]
            else:
                raise KeyError(f"cannot traverse {part!r} in placeholder {expr!r}")
        return copy.deepcopy(current)

    if expr not in inputs:
        raise KeyError(f"missing input key {expr!r}")
    return copy.deepcopy(inputs[expr])


class _SignedMissingStepIndexManifest(SmartScriptManifest):
    """Signed manifest loaded with missing ``step_index``; fails integrity honestly."""

    def verify_integrity(self, script_path: Path | str | None = None) -> tuple[bool, str]:
        return False, "manifest_sha256 mismatch: missing step_index in signed manifest"


def _normalize_legacy_manifest_dict(
    raw: dict[str, Any],
    *,
    skill_id: str = "",
    default_version: int = 1,
) -> tuple[dict[str, Any], bool]:
    """Normalize missing legacy fields in-memory without altering signatures or disk files.

    Returns ``(normalized_dict, signed_missing_step_index)``.
    """
    if not isinstance(raw, dict):
        raise ValueError("SmartScriptManifest must be a dict")
    raw_steps = raw.get("steps")
    is_unsigned_legacy = not str(raw.get("manifest_sha256") or "").strip()

    needs_norm = False
    signed_missing_step_index = False
    if isinstance(raw_steps, list):
        for step in raw_steps:
            if not isinstance(step, dict):
                continue
            if "step_index" not in step or step.get("step_index") is None:
                needs_norm = True
                if not is_unsigned_legacy:
                    signed_missing_step_index = True
                break
            if is_unsigned_legacy and (
                not step.get("step_kind")
                or not step.get("modality")
                or not step.get("action")
                or not isinstance(step.get("params"), dict)
            ):
                needs_norm = True
                break
    if is_unsigned_legacy and (
        "skill_id" not in raw or "workflow_name" not in raw or "version" not in raw
    ):
        needs_norm = True
    if not needs_norm:
        return raw, False

    normalized = copy.deepcopy(raw)
    if is_unsigned_legacy:
        if skill_id and not normalized.get("skill_id"):
            normalized["skill_id"] = skill_id
        if not normalized.get("workflow_name"):
            normalized["workflow_name"] = str(normalized.get("skill_id") or skill_id)
        if normalized.get("version") is None:
            normalized["version"] = int(default_version)

    if isinstance(normalized.get("steps"), list):
        norm_steps: list[Any] = []
        for idx, step in enumerate(normalized["steps"]):
            if not isinstance(step, dict):
                norm_steps.append(step)
                continue
            s = dict(step)
            if "step_index" not in s or s.get("step_index") is None:
                s["step_index"] = idx
                if not is_unsigned_legacy:
                    signed_missing_step_index = True
            if is_unsigned_legacy:
                if not s.get("step_kind"):
                    s["step_kind"] = str(s.get("kind") or "shell")
                if not s.get("modality"):
                    s["modality"] = "cli"
                if not s.get("action"):
                    s["action"] = str(s.get("command") or s["step_kind"])
                if not isinstance(s.get("params"), dict):
                    raw_cmd = s.get("command")
                    if s["step_kind"] == "shell" and isinstance(raw_cmd, str) and raw_cmd.strip():
                        try:
                            argv = shlex.split(raw_cmd, posix=(os.name != "nt"))
                            if os.name == "nt":
                                argv = [
                                    tok[1:-1]
                                    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"')
                                    else tok
                                    for tok in argv
                                ]
                        except ValueError:
                            argv = [raw_cmd]
                        s["params"] = {"argv": argv}
                    else:
                        s["params"] = {}
            norm_steps.append(s)
        normalized["steps"] = norm_steps

    return normalized, signed_missing_step_index


# ---------------------------------------------------------------------------
# SmartScriptStore
# ---------------------------------------------------------------------------


class SmartScriptStore:
    """On-disk store for versioned SmartScript manifests and scripts."""

    def __init__(
        self,
        store_dir: Path | str = ".ops/smartscripts",
        *,
        include_builtin: bool = True,
    ) -> None:
        self.store_dir = Path(store_dir)
        self.include_builtin = bool(include_builtin)
        self._locks_guard = threading.Lock()
        self._skill_locks: dict[str, threading.Lock] = {}

    def _get_skill_lock(self, skill_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._skill_locks.get(skill_id)
            if lock is None:
                lock = threading.Lock()
                self._skill_locks[skill_id] = lock
            return lock

    def skill_dir(self, skill_id: str) -> Path:
        """Return the directory path for ``skill_id``, rejecting traversal."""
        if not isinstance(skill_id, str) or not skill_id.strip():
            raise ValueError("skill_id must be a non-empty string")
        if "/" in skill_id or "\\" in skill_id or ".." in skill_id:
            raise ValueError(f"invalid skill_id {skill_id!r}: path traversal rejected")
        return self.store_dir / skill_id

    def list_skills(self) -> list[dict[str, Any]]:
        """Scan ``store_dir`` and return summary dicts for discovered skills."""
        builtin_catalog: dict[str, Any] = {}
        try:
            from .fleet_ops import get_fleet_catalog

            builtin_catalog = get_fleet_catalog()
        except ImportError:
            pass
        builtin_ids = set(builtin_catalog.keys())

        results: list[dict[str, Any]] = []
        disk_ids: set[str] = set()
        if self.store_dir.is_dir():
            for entry in sorted(self.store_dir.iterdir(), key=lambda p: p.name):
                if not entry.is_dir():
                    continue
                active_path = entry / "active.json"
                versions = _discover_versions(entry)
                if not active_path.is_file() and not versions:
                    continue
                skill_id = entry.name
                disk_ids.add(skill_id)
                summary: dict[str, Any] = {
                    "skill_id": skill_id,
                    "workflow_name": skill_id,
                    "active_version": None,
                    "versions": versions,
                    "enabled": False,
                    "rollback_disabled": False,
                    "degraded": False,
                    "provenance": "live_execution",
                    "step_count": 0,
                    "store_path": str(entry),
                    "builtin": skill_id in builtin_ids,
                    "materialized": True,
                }
                try:
                    active_version = self.get_active_version(skill_id)
                    manifest, _, _ = self.load_manifest(skill_id, active_version)
                    summary.update(
                        {
                            "workflow_name": manifest.workflow_name,
                            "active_version": active_version,
                            "versions": versions or [active_version],
                            "enabled": bool(manifest.enabled),
                            "rollback_disabled": bool(manifest.rollback_disabled),
                            "degraded": bool(manifest.degraded),
                            "provenance": manifest.provenance,
                            "step_count": len(manifest.steps),
                        }
                    )
                except Exception as exc:
                    summary["error"] = f"{type(exc).__name__}: {exc}"
                results.append(summary)

        if self.include_builtin:
            for skill_id, spec in sorted(builtin_catalog.items()):
                if skill_id in disk_ids:
                    continue
                results.append(
                    {
                        "skill_id": skill_id,
                        "workflow_name": getattr(spec, "workflow_name", skill_id),
                        "active_version": 1,
                        "versions": [1],
                        "enabled": True,
                        "rollback_disabled": False,
                        "degraded": False,
                        "provenance": "live_execution",
                        "step_count": len(getattr(spec, "steps", ())),
                        "store_path": str(self.skill_dir(skill_id)),
                        "builtin": True,
                        "materialized": False,
                    }
                )
        return results

    def ensure_builtin(self, skill_id: str) -> bool:
        """Materialize a built-in fleet skill on disk if not yet present or incomplete."""
        if not self.include_builtin:
            return False
        with self._get_skill_lock(skill_id):
            sdir = self.skill_dir(skill_id)
            if (
                sdir.is_dir()
                and (sdir / "v1_script.py").is_file()
                and (sdir / "v1.manifest.json").is_file()
                and (sdir / "active.json").is_file()
            ):
                return False
            try:
                from .fleet_ops import get_fleet_catalog, materialize_fleet_skill
            except ImportError:
                return False
            if skill_id not in get_fleet_catalog():
                return False
            materialize_fleet_skill(skill_id, self.store_dir)
            return True

    def get_active_version(self, skill_id: str) -> int:
        """Return the active version integer for ``skill_id``."""
        sdir = self.skill_dir(skill_id)
        if not sdir.is_dir():
            raise FileNotFoundError(f"skill directory not found: {sdir}")
        active_path = sdir / "active.json"
        if active_path.is_file():
            data = json.loads(active_path.read_text(encoding="utf-8"))
            if "active_version" not in data:
                raise ValueError(f"active.json missing 'active_version': {active_path}")
            return int(data["active_version"])
        versions = _discover_versions(sdir)
        if not versions:
            raise FileNotFoundError(f"no manifest versions found for skill {skill_id!r} in {sdir}")
        return max(versions)

    def load_manifest(
        self,
        skill_id: str,
        version: int | None = None,
    ) -> tuple[SmartScriptManifest, Path, Path]:
        """Load ``(manifest, manifest_path, script_path)`` for ``skill_id``."""
        sdir = self.skill_dir(skill_id)
        if self.include_builtin and (version is None or version == 1):
            self.ensure_builtin(skill_id)
        resolved_version = self.get_active_version(skill_id) if version is None else int(version)
        manifest_path = sdir / f"v{resolved_version}.manifest.json"
        if not manifest_path.is_file():
            raise FileNotFoundError(f"manifest not found: {manifest_path}")
        manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_data, signed_missing_step_index = _normalize_legacy_manifest_dict(
            manifest_raw,
            skill_id=skill_id,
            default_version=resolved_version,
        )
        manifest_cls = (
            _SignedMissingStepIndexManifest
            if signed_missing_step_index
            else SmartScriptManifest
        )
        manifest = manifest_cls.from_dict(manifest_data)
        script_name = manifest.script_filename or f"v{resolved_version}_script.py"
        script_path = sdir / script_name
        return manifest, manifest_path, script_path

    def rollback(
        self,
        skill_id: str,
        to_version: int,
        reason: str = "operator_rollback",
    ) -> dict[str, Any]:
        """Atomically roll ``active.json`` back to an integrity-verified version."""
        target_version = int(to_version)
        sdir = self.skill_dir(skill_id)
        active_path = sdir / "active.json"

        prev_version: int | None = None
        existing: dict[str, Any] = {}
        if active_path.is_file():
            existing = json.loads(active_path.read_text(encoding="utf-8"))
            if "active_version" in existing and existing["active_version"] is not None:
                prev_version = int(existing["active_version"])

        manifest, _, script_path = self.load_manifest(skill_id, target_version)
        if not script_path.is_file():
            raise FileNotFoundError(f"script file not found for rollback target: {script_path}")

        ok, integrity_reason = manifest.verify_integrity(script_path)
        if not ok:
            raise ValueError(
                f"rollback target {skill_id}@v{target_version} failed integrity check: {integrity_reason}"
            )

        versions = sorted(set(_discover_versions(sdir)) | set(existing.get("versions", [])) | {target_version})
        history = list(existing.get("history", []))
        history.append(
            {
                "action": "rollback",
                "from_version": prev_version,
                "to_version": target_version,
                "reason": reason,
                "timestamp_utc": _utc_now_iso(),
            }
        )
        updated: dict[str, Any] = {
            "skill_id": skill_id,
            "active_version": target_version,
            "versions": versions,
            "history": history,
        }
        _atomic_write_json(active_path, updated)
        return updated


# ---------------------------------------------------------------------------
# SmartScriptExecutionReceipt
# ---------------------------------------------------------------------------


@dataclass
class SmartScriptExecutionReceipt:
    """Typed receipt emitted for every SmartScript execution attempt."""

    receipt_id: str
    timestamp_utc: str
    skill_id: str
    version: int
    workflow_name: str
    execution_mode: str
    hit_or_miss: str
    success: bool
    healed: bool = False
    healed_to_version: int | None = None
    fallback_to_system2: bool = False
    fallback_reason: str | None = None
    failed_step_index: int | None = None
    error_details: dict[str, Any] | None = None
    step_outputs: list[dict[str, Any]] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0
    tokens_used: int = 0
    baseline_tokens_saved: int = 0
    execution_id: str | None = None
    parent_event_id: str | None = None
    provenance: str | None = None
    ledger_path: str | None = None
    tokens_saved_est: int = 0
    deopt_payload: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "receipt_id": self.receipt_id,
            "timestamp_utc": self.timestamp_utc,
            "skill_id": self.skill_id,
            "version": self.version,
            "workflow_name": self.workflow_name,
            "execution_mode": self.execution_mode,
            "hit_or_miss": self.hit_or_miss,
            "success": self.success,
            "healed": self.healed,
            "healed_to_version": self.healed_to_version,
            "fallback_to_system2": self.fallback_to_system2,
            "fallback_reason": self.fallback_reason,
            "failed_step_index": self.failed_step_index,
            "error_details": copy.deepcopy(self.error_details),
            "step_outputs": copy.deepcopy(self.step_outputs),
            "outputs": copy.deepcopy(self.outputs),
            "latency_ms": self.latency_ms,
            "tokens_used": self.tokens_used,
            "baseline_tokens_saved": self.baseline_tokens_saved,
            "execution_id": self.execution_id,
            "parent_event_id": self.parent_event_id,
            "provenance": self.provenance,
            "ledger_path": self.ledger_path,
            "tokens_saved_est": self.tokens_saved_est,
        }
        if self.deopt_payload is not None:
            payload["deopt_payload"] = copy.deepcopy(self.deopt_payload)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SmartScriptExecutionReceipt:
        return cls(
            receipt_id=str(data["receipt_id"]),
            timestamp_utc=str(data["timestamp_utc"]),
            skill_id=str(data["skill_id"]),
            version=int(data["version"]),
            workflow_name=str(data["workflow_name"]),
            execution_mode=str(data["execution_mode"]),
            hit_or_miss=str(data["hit_or_miss"]),
            success=bool(data["success"]),
            healed=bool(data.get("healed", False)),
            healed_to_version=(
                int(data["healed_to_version"])
                if data.get("healed_to_version") is not None
                else None
            ),
            fallback_to_system2=bool(data.get("fallback_to_system2", False)),
            fallback_reason=(
                str(data["fallback_reason"])
                if data.get("fallback_reason") is not None
                else None
            ),
            failed_step_index=(
                int(data["failed_step_index"])
                if data.get("failed_step_index") is not None
                else None
            ),
            error_details=(
                copy.deepcopy(data["error_details"])
                if data.get("error_details") is not None
                else None
            ),
            step_outputs=copy.deepcopy(list(data.get("step_outputs", []))),
            outputs=copy.deepcopy(dict(data.get("outputs", {}))),
            latency_ms=float(data.get("latency_ms", 0.0)),
            tokens_used=int(data.get("tokens_used", 0)),
            baseline_tokens_saved=int(data.get("baseline_tokens_saved", 0)),
            execution_id=data.get("execution_id"),
            parent_event_id=data.get("parent_event_id"),
            provenance=data.get("provenance"),
            ledger_path=data.get("ledger_path"),
            tokens_saved_est=int(data.get("tokens_saved_est", data.get("baseline_tokens_saved", 0))),
            deopt_payload=(
                copy.deepcopy(data["deopt_payload"])
                if data.get("deopt_payload") is not None
                else None
            ),
        )


# ---------------------------------------------------------------------------
# SmartScriptRuntime
# ---------------------------------------------------------------------------


class SmartScriptRuntime:
    """Guarded System-1 executor for versioned SmartScripts."""

    def __init__(
        self,
        store_dir: Path | str = ".ops/smartscripts",
        callable_registry: dict[str, Callable[..., Any]] | None = None,
        cul_adapter: Callable[[SmartScriptStep, dict[str, Any]], dict[str, Any]] | None = None,
        healer: SelfHealingEngine | None = None,
        receipt_log_path: Path | str | None = None,
        ledger_path: Path | str | None = None,
    ) -> None:
        self.store = SmartScriptStore(store_dir)
        fleet_callables: dict[str, Callable[..., Any]] = {}
        try:
            from .fleet_ops import get_fleet_callable_registry

            fleet_callables = get_fleet_callable_registry()
        except ImportError:
            pass
        self.callable_registry: dict[str, Callable[..., Any]] = {
            **fleet_callables,
            **(callable_registry or {}),
        }
        self.cul_adapter = cul_adapter
        self.healer = healer
        self.receipt_log_path = (
            Path(receipt_log_path)
            if receipt_log_path is not None
            else self.store.store_dir / "exec_receipts.jsonl"
        )
        self.ledger_path = (
            Path(ledger_path)
            if ledger_path is not None
            else self.store.store_dir.parent / "capability_ledger.jsonl"
        )
        self.pic_cache = PolymorphicInlineCache(k_max=PIC_K_MAX)
        self.abort_tracker = TraceAbortTracker(max_aborts=TRACE_MAX_ABORTS)

    def render_step_params(
        self,
        params: Any,
        inputs: dict[str, Any],
        step_outputs: list[dict[str, Any]],
        *,
        defer_unresolved_steps: bool = False,
    ) -> Any:
        """Pure template substitution for ``{{key}}`` and ``{{steps.<idx>.outputs.<field>}}``."""
        if isinstance(params, str):
            full_match = _FULL_PLACEHOLDER_RE.match(params)
            if full_match:
                expr = full_match.group(1)
                try:
                    return _resolve_placeholder(expr, inputs, step_outputs)
                except (KeyError, IndexError):
                    if defer_unresolved_steps and expr.strip().startswith("steps."):
                        return params
                    raise

            def _replace(match: re.Match[str]) -> str:
                expr = match.group(1)
                try:
                    resolved = _resolve_placeholder(expr, inputs, step_outputs)
                    return str(resolved)
                except (KeyError, IndexError):
                    if defer_unresolved_steps and expr.strip().startswith("steps."):
                        return match.group(0)
                    raise

            return _PLACEHOLDER_RE.sub(_replace, params)
        if isinstance(params, list):
            return [
                self.render_step_params(
                    item,
                    inputs,
                    step_outputs,
                    defer_unresolved_steps=defer_unresolved_steps,
                )
                for item in params
            ]
        if isinstance(params, tuple):
            return tuple(
                self.render_step_params(
                    item,
                    inputs,
                    step_outputs,
                    defer_unresolved_steps=defer_unresolved_steps,
                )
                for item in params
            )
        if isinstance(params, dict):
            return {
                k: self.render_step_params(
                    v,
                    inputs,
                    step_outputs,
                    defer_unresolved_steps=defer_unresolved_steps,
                )
                for k, v in params.items()
            }
        return copy.deepcopy(params)

    def execute_step(
        self,
        step: SmartScriptStep,
        resolved_params: dict[str, Any],
        context: dict[str, Any],
        *,
        health_target: tuple[Path, int | None] | None = None,
    ) -> dict[str, Any]:
        """Execute a single ``SmartScriptStep`` safely with bounded retries."""
        ok, reason = validate_step_safety(step)
        if ok and step.step_kind == "shell":
            argv = resolved_params.get("argv")
            if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
                ok, reason = False, "shell step requires non-empty list of string argv"
            else:
                jit_root = context.get("jit_root")
                if jit_root is not None:
                    from .autonomic_jit_distiller import jit_argv_rejection_reason

                    # Rendered values and filesystem links can change since compilation.
                    rejection = jit_argv_rejection_reason(argv, jit_root)
                    if rejection:
                        ok, reason = False, rejection
                if ok and any("<USER_HOME>" in tok for tok in argv):
                    from .autonomic_jit_distiller import resolve_user_home_in_argv

                    expanded_argv, resolve_err = resolve_user_home_in_argv(
                        argv,
                        repo_root=jit_root,
                    )
                    if resolve_err:
                        ok, reason = False, resolve_err
                    else:
                        resolved_params = {**resolved_params, "argv": expanded_argv}
                if ok and jit_root is not None:
                    resolved_params = {**resolved_params, "cwd": str(jit_root)}
        if not ok:
            return {
                "step_index": step.step_index,
                "step_kind": step.step_kind,
                "action": step.action,
                "exit_code": 1,
                "stdout": "",
                "stderr": reason,
                "outputs": {},
                "latency_ms": 0.0,
                "tokens_used": 0,
                "succeeded": False,
                "attempts": 0,
                "error_message": f"unsafe step: {reason}",
            }

        max_retries = max(0, int(step.retry_max))
        backoff_s = max(0.0, float(step.retry_backoff_s))
        t_start = time.perf_counter()

        last_result: dict[str, Any] = {}
        attempts = 0
        for attempt_idx in range(max_retries + 1):
            # A prior attempt or a concurrent operator may have retired the
            # skill. Never hold the lifecycle lock while running user code.
            if health_target is not None:
                state, _ = _dispatch_state(*health_target)
                if state not in _RUNNABLE_HEALTH_STATES:
                    return {
                        "step_index": step.step_index, "succeeded": False, "attempts": attempts,
                        "health_veto": f"health_{state}", "exit_code": 1,
                    }
            attempts = attempt_idx + 1
            last_result = self._execute_step_once(step, resolved_params, context)
            if last_result.get("succeeded"):
                break
            if attempt_idx < max_retries and backoff_s > 0.0:
                time.sleep(backoff_s)

        last_result["latency_ms"] = (time.perf_counter() - t_start) * 1000.0
        last_result["attempts"] = attempts
        if (
            last_result.get("succeeded")
            and not last_result.get("skipped")
            and not _is_trivial_noop_step(step, resolved_params)
        ):
            last_result["baseline_tokens"] = max(0, int(step.avg_tokens_used))
        return last_result

    def _execute_step_once(
        self,
        step: SmartScriptStep,
        resolved_params: dict[str, Any],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        kind = step.step_kind
        stdout = ""
        stderr = ""
        exit_code = 0
        outputs: dict[str, Any] = {}
        tokens_used = 0
        error_message = ""
        succeeded = False

        if kind == "shell":
            argv = resolved_params["argv"]
            cwd = resolved_params.get("cwd")
            raw_env = resolved_params.get("env")
            env: dict[str, str] | None = None
            if isinstance(raw_env, dict):
                env = {str(k): str(v) for k, v in raw_env.items()}
            try:
                proc = subprocess.run(
                    argv,
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=step.timeout_s,
                    cwd=cwd,
                    env=env,
                    **windows_silent_subprocess_kwargs(),
                )
                context["shell_started"] = True
                stdout = proc.stdout or ""
                stderr = proc.stderr or ""
                exit_code = int(proc.returncode)
                outputs = {"stdout": stdout, "stderr": stderr, "exit_code": exit_code}
                succeeded = exit_code == int(step.expected_exit_code)
                if not succeeded:
                    error_message = f"exit_code {exit_code} != expected {step.expected_exit_code}"
            except subprocess.TimeoutExpired as exc:
                context["shell_started"] = True
                stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
                exit_code = 124
                outputs = {"stdout": stdout, "stderr": stderr, "exit_code": exit_code}
                error_message = f"TimeoutExpired after {step.timeout_s}s"
            except OSError as exc:
                exit_code = 1
                stderr = str(exc)
                outputs = {"stdout": "", "stderr": stderr, "exit_code": exit_code}
                error_message = f"OSError: {exc}"

        elif kind == "python_callable":
            callable_name = step.action or str(resolved_params.get("callable_name", ""))
            fn = self.callable_registry.get(callable_name)
            if fn is None:
                exit_code = 1
                error_message = f"callable {callable_name!r} not found in registry"
                stderr = error_message
            else:
                try:
                    if "args" in resolved_params or "kwargs" in resolved_params:
                        call_args = resolved_params.get("args", ())
                        call_kwargs = resolved_params.get("kwargs", {})
                        ret = fn(*call_args, **call_kwargs)
                    else:
                        filtered = {
                            k: v
                            for k, v in resolved_params.items()
                            if k != "callable_name"
                        }
                        ret = fn(**filtered)
                    if isinstance(ret, dict):
                        outputs = copy.deepcopy(ret)
                        if "exit_code" in ret:
                            exit_code = int(ret["exit_code"])
                            succeeded = exit_code == int(step.expected_exit_code)
                            if not succeeded:
                                error_message = f"exit_code {exit_code} != expected {step.expected_exit_code}"
                        else:
                            exit_code = 0
                            succeeded = True
                    else:
                        outputs = {"result": copy.deepcopy(ret)}
                        exit_code = 0
                        succeeded = True
                except Exception as exc:
                    exit_code = 1
                    stderr = f"{type(exc).__name__}: {exc}"
                    error_message = stderr

        elif kind == "cul_action":
            if self.cul_adapter is None:
                exit_code = 1
                error_message = "no cul_adapter configured"
                stderr = error_message
            else:
                try:
                    ret = self.cul_adapter(step, resolved_params)
                    if isinstance(ret, dict):
                        outputs = copy.deepcopy(ret.get("outputs", ret))
                        exit_code = int(ret.get("exit_code", 0))
                        stdout = str(ret.get("stdout", ""))
                        stderr = str(ret.get("stderr", ""))
                        tokens_used = int(ret.get("tokens_used", 0))
                        if "succeeded" in ret:
                            succeeded = bool(ret["succeeded"])
                        else:
                            succeeded = exit_code == int(step.expected_exit_code)
                        if not succeeded:
                            error_message = str(
                                ret.get("error_message")
                                or f"cul_action failed with exit_code {exit_code}"
                            )
                    else:
                        outputs = {"result": copy.deepcopy(ret)}
                        exit_code = 0
                        succeeded = True
                except Exception as exc:
                    exit_code = 1
                    stderr = f"{type(exc).__name__}: {exc}"
                    error_message = stderr

        elif kind == "assertion":
            raw_cond = resolved_params.get("condition")
            if raw_cond is not None:
                cond = (
                    raw_cond
                    if isinstance(raw_cond, SkillCondition)
                    else SkillCondition.from_dict(raw_cond)
                )
                cond_ok, cond_reason = _evaluate_condition(cond, context)
                succeeded = cond_ok
                exit_code = 0 if cond_ok else 1
                outputs = {"passed": cond_ok, "reason": cond_reason}
                if not cond_ok:
                    error_message = cond_reason
                    stderr = cond_reason
            else:
                passed = bool(resolved_params.get("passed", False))
                succeeded = passed
                exit_code = 0 if passed else 1
                outputs = {"passed": passed}
                if not passed:
                    error_message = str(resolved_params.get("message") or "assertion failed")
                    stderr = error_message

        else:
            exit_code = 1
            error_message = f"unsupported step_kind {kind!r}"
            stderr = error_message

        return {
            "step_index": step.step_index,
            "step_kind": kind,
            "action": step.action,
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "outputs": outputs,
            "latency_ms": 0.0,
            "tokens_used": tokens_used,
            "succeeded": succeeded,
            "attempts": 1,
            "error_message": error_message,
        }

    def _validate_inputs(
        self,
        manifest: SmartScriptManifest,
        inputs: dict[str, Any],
    ) -> tuple[bool, dict[str, Any], str]:
        effective: dict[str, Any] = copy.deepcopy(inputs)
        for spec in manifest.input_schema:
            name = spec.name
            if name not in effective:
                if spec.required and spec.default is None:
                    return False, {}, f"missing required input {name!r}"
                if spec.default is not None:
                    effective[name] = copy.deepcopy(spec.default)
                continue
            val = effective[name]
            if not _matches_param_type(val, spec.param_type):
                return (
                    False,
                    {},
                    f"input {name!r} expected type {spec.param_type!r}, got {type(val).__name__}",
                )
            if spec.allowed_values is not None:
                if not any(_strict_equal(val, allowed) for allowed in spec.allowed_values):
                    return (
                        False,
                        {},
                        f"input {name!r}={val!r} not in allowed_values {spec.allowed_values!r}",
                    )
        for key, pattern in manifest.input_patterns.items():
            if key not in effective:
                continue
            try:
                matched = re.fullmatch(pattern, str(effective[key]))
            except re.error as exc:
                return False, {}, f"invalid input_patterns regex for {key!r}: {exc}"
            if matched is None:
                return (
                    False,
                    {},
                    f"input {key!r}={effective[key]!r} did not match pattern {pattern!r}",
                )
        return True, effective, ""

    def _record_receipt(
        self,
        receipt: SmartScriptExecutionReceipt,
        *,
        execution_id: str | None = None,
        parent_event_id: str | None = None,
        provenance: str | None = None,
        ledger_path: Path | str | None = None,
    ) -> SmartScriptExecutionReceipt:
        target_ledger = Path(ledger_path) if ledger_path is not None else self.ledger_path
        if execution_id is not None:
            receipt.execution_id = execution_id
        if parent_event_id is not None:
            receipt.parent_event_id = parent_event_id
        if provenance is not None:
            receipt.provenance = provenance
        if receipt.ledger_path is None:
            receipt.ledger_path = str(target_ledger)
        is_live_effective = (
            receipt.execution_mode != "dry_run"
            and receipt.success
            and _has_live_work(receipt.step_outputs)
        )
        if not is_live_effective:
            baseline = 0
            receipt.baseline_tokens_saved = 0
            receipt.tokens_saved_est = 0
        else:
            baseline = sum(entry.get("baseline_tokens", 0) for entry in receipt.step_outputs)
            receipt.baseline_tokens_saved = max(0, baseline - receipt.tokens_used)
            receipt.tokens_saved_est = receipt.baseline_tokens_saved

        self.receipt_log_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_append_jsonl(self.receipt_log_path, receipt.to_dict())
        if is_live_effective:
            executed_steps = sum(
                1 for entry in receipt.step_outputs
                if isinstance(entry, dict) and not entry.get("skipped")
            )
            detail: dict[str, Any] = {
                "receipt_id": receipt.receipt_id,
                "execution_mode": receipt.execution_mode,
                "version": receipt.version,
                "effective": 1,
                "executed_steps": executed_steps,
                "tokens_saved_est": receipt.tokens_saved_est,
                "baseline_measured": baseline > 0,
            }
            measured_benefit = (
                receipt.outputs.get("measured_benefit")
                if isinstance(receipt.outputs, Mapping)
                else None
            )
            if _is_valid_measured_benefit(measured_benefit):
                detail["measured_benefit"] = copy.deepcopy(dict(measured_benefit))
            kwargs: dict[str, Any] = {
                "capability_id": receipt.skill_id,
                "state": "effective",
                "kind": "smartscript",
                "detail": detail,
            }
            if receipt.execution_id is not None:
                kwargs["execution_id"] = receipt.execution_id
            if receipt.parent_event_id is not None:
                kwargs["parent_event_id"] = receipt.parent_event_id
            if receipt.provenance is not None:
                kwargs["provenance"] = receipt.provenance
            ev = emit_capability_ledger_event(target_ledger, **kwargs)
            self._last_effective_event_id = ev.get("event_id")
        return receipt

    def _update_health_on_failure(
        self,
        skill_id: str,
        version: int,
        reason: str,
        *,
        manifest: SmartScriptManifest | None = None,
        manifest_path: Path | None = None,
        failure_class: str | None = None,
        exit_code: int | None = None,
        stderr: str = "",
        stdout: str = "",
        outputs: Mapping[str, Any] | None = None,
        step_kind: str = "",
        step_timeout_s: float | None = None,
    ) -> tuple[str, int, bool]:
        """Update `health.json`, `active.json`, and `manifest` on unhealed failure.

        Classifies failures into ``POST_COMMIT_NONFATAL``, ``TRANSIENT``,
        ``STRUCTURAL_DRIFT``, or ``EXECUTION_FAILURE`` before mutating state so
        transient glitches enter ``cooling`` instead of permanently poisoning
        skills on ``fails=1``.

        Returns ``(health_transition, consecutive_failures, auto_rolled_back)``.
        """
        resolved_class = failure_class or classify_execution_failure(
            exit_code=exit_code,
            error_message=reason,
            stderr=stderr,
            stdout=stdout,
            outputs=outputs,
            step_kind=step_kind,
            skill_id=skill_id,
        )
        sdir = self.store.skill_dir(skill_id)
        if not sdir.is_dir():
            return "healthy->cooling" if resolved_class == FAILURE_CLASS_TRANSIENT else "healthy->degraded", 1, False

        with _health_lock(sdir):
            prev_state, health, active_data = _health_snapshot(sdir, version)
            if prev_state not in _RUNNABLE_HEALTH_STATES:
                return f"{prev_state}->{prev_state}", int(health.get("consecutive_failures", 0)), False

            if resolved_class == FAILURE_CLASS_POST_COMMIT_NONFATAL:
                return f"{prev_state}->{prev_state}", int(health.get("consecutive_failures", 0)), False

            active_path = sdir / "active.json"
            health_path = sdir / "health.json"
            now_dt = datetime.now(timezone.utc)
            now_iso = _utc_now_iso()
            consecutive = int(health.get("consecutive_failures", 0))
            transient_failures = int(health.get("transient_failures", 0))
            structural_failures = int(health.get("structural_failures", 0))
            cooling_until_utc = str(health.get("cooling_until_utc", ""))
            recommended_timeout_s = health.get("recommended_timeout_s")

            if resolved_class == FAILURE_CLASS_TRANSIENT:
                transient_failures += 1
                cooling_until_utc = (
                    now_dt + timedelta(seconds=COOLING_DURATION_SECONDS)
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
                base_t = float(step_timeout_s or recommended_timeout_s or 120.0)
                recommended_timeout_s = min(600.0, max(180.0, round(base_t * 1.5, 1)))
                if transient_failures >= TRANSIENT_DEGRADE_THRESHOLD:
                    new_state = "degraded"
                else:
                    new_state = "cooling" if prev_state in ("healthy", "cooling") else prev_state
            elif resolved_class == FAILURE_CLASS_STRUCTURAL_DRIFT:
                structural_failures += 1
                consecutive += 1
                if prev_state == "degraded" and consecutive >= QUARANTINE_FAILURE_THRESHOLD:
                    new_state = "quarantined"
                elif structural_failures >= STRUCTURAL_DEGRADE_THRESHOLD:
                    new_state = "degraded"
                else:
                    new_state = prev_state
                try:
                    _enqueue_canary_skill(
                        self.store.store_dir,
                        skill_id,
                        reason=reason,
                        failure_class=resolved_class,
                    )
                except OSError:
                    pass
            else:
                consecutive += 1
                degrade_after = DEFAULT_DEGRADE_AFTER
                if manifest is not None and isinstance(manifest.deopt_policy, dict):
                    raw_da = manifest.deopt_policy.get("degrade_after")
                    if type(raw_da) is int and raw_da >= 1:
                        degrade_after = raw_da
                if prev_state in ("healthy", "cooling"):
                    new_state = "degraded" if consecutive >= degrade_after else prev_state
                elif consecutive >= QUARANTINE_FAILURE_THRESHOLD:
                    new_state = "quarantined"
                else:
                    new_state = prev_state

            health_transition = f"{prev_state}->{new_state}"
            auto_rolled_back = False

            health_payload: dict[str, Any] = {
                **health,
                "skill_id": skill_id,
                "version": version,
                "health_state": new_state,
                "degraded": new_state in ("degraded", "quarantined"),
                "consecutive_failures": consecutive,
                "transient_failures": transient_failures,
                "structural_failures": structural_failures,
                "last_failure_class": resolved_class,
                "last_failure_reason": reason,
                "last_failure_utc": now_iso,
            }
            if cooling_until_utc:
                health_payload["cooling_until_utc"] = cooling_until_utc
            if recommended_timeout_s is not None:
                health_payload["recommended_timeout_s"] = recommended_timeout_s
            if prev_state == "degraded":
                health_payload["last_probe_utc"] = now_iso
            _atomic_write_json(health_path, health_payload)

            if manifest is not None and manifest_path is not None and manifest_path.is_file():
                try:
                    manifest.degraded = new_state in ("degraded", "quarantined")
                    if hasattr(manifest, "consecutive_failures"):
                        setattr(manifest, "consecutive_failures", consecutive)
                    manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                    manifest_raw["degraded"] = bool(manifest.degraded)
                    manifest_raw["consecutive_failures"] = consecutive
                    _atomic_write_json(manifest_path, manifest_raw)
                except (OSError, json.JSONDecodeError):
                    pass

            if active_path.is_file():
                active_data["health_state"] = new_state
                active_data["consecutive_failures"] = consecutive
                _atomic_write_json(active_path, active_data)

            if new_state == "quarantined":
                prev_version = active_data.get("previous_version")
                if prev_version is not None and int(prev_version) != int(version):
                    try:
                        self.store.rollback(
                            skill_id,
                            int(prev_version),
                            reason=f"auto_quarantine_after_{consecutive}_failures",
                        )
                        auto_rolled_back = True
                    except (FileNotFoundError, ValueError):
                        auto_rolled_back = False

            try:
                update_capability_index(self.store.store_dir)
            except Exception as exc:
                logger.warning(
                    "Failed to update capability index at %s: %s",
                    self.store.store_dir,
                    exc,
                )

        return health_transition, consecutive, auto_rolled_back

    def _update_health_on_success(
        self,
        skill_id: str,
        version: int,
        *,
        manifest: SmartScriptManifest | None = None,
        manifest_path: Path | None = None,
    ) -> bool:
        """Clear sticky ``degraded`` or ``cooling`` state on a verified non-null live success.

        Never clears ``quarantined`` or ``retired`` states. Returns ``True`` if
        recovery state was written.
        """
        sdir = self.store.skill_dir(skill_id)
        if not sdir.is_dir():
            return False

        with _health_lock(sdir):
            health_state, health, active_data = _health_snapshot(sdir, version)
            if health_state not in _RUNNABLE_HEALTH_STATES:
                return False

            active_path = sdir / "active.json"
            health_path = sdir / "health.json"
            consecutive = int(
                health.get("consecutive_failures", active_data.get("consecutive_failures", 0)) or 0
            )
            transient_failures = int(health.get("transient_failures", 0) or 0)
            structural_failures = int(health.get("structural_failures", 0) or 0)
            manifest_degraded = bool(getattr(manifest, "degraded", False)) if manifest is not None else False
            manifest_failures = (
                int(getattr(manifest, "consecutive_failures", 0) or 0) if manifest is not None else 0
            )
            needs_recovery = (
                health_state in ("degraded", "cooling")
                or bool(health.get("degraded"))
                or consecutive > 0
                or transient_failures > 0
                or structural_failures > 0
                or manifest_degraded
                or manifest_failures > 0
            )
            if not needs_recovery:
                return False

            health_payload: dict[str, Any] = {
                **health,
                "skill_id": skill_id,
                "version": version,
                "health_state": "healthy",
                "degraded": False,
                "consecutive_failures": 0,
                "transient_failures": 0,
                "structural_failures": 0,
                "cooling_until_utc": "",
                "half_open_probe": False,
                "last_recovery_utc": _utc_now_iso(),
            }
            _atomic_write_json(health_path, health_payload)

            if active_path.is_file():
                active_data["health_state"] = "healthy"
                active_data["consecutive_failures"] = 0
                _atomic_write_json(active_path, active_data)

            if manifest is not None:
                manifest.degraded = False
                if hasattr(manifest, "consecutive_failures"):
                    setattr(manifest, "consecutive_failures", 0)
            if manifest_path is not None and manifest_path.is_file():
                try:
                    manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                    manifest_raw["degraded"] = False
                    manifest_raw["consecutive_failures"] = 0
                    _atomic_write_json(manifest_path, manifest_raw)
                except (OSError, json.JSONDecodeError):
                    pass

            try:
                update_capability_index(self.store.store_dir)
            except Exception as exc:
                logger.warning(
                    "Failed to update capability index at %s: %s",
                    self.store.store_dir,
                    exc,
                )

        return True

    def _emit_deopt_bailout(
        self,
        *,
        skill_id: str,
        version: int,
        failed_step_index: int | None,
        commit_point_index: int | None,
        failed_assertion: str,
        stdout_excerpt: str,
        stderr_excerpt: str,
        health_transition: str,
        consecutive_failures: int,
        manifest: SmartScriptManifest | None = None,
        repo_root: Path | str | None = None,
        executed_steps: Sequence[Any] = (),
    ) -> dict[str, Any]:
        """Build the frozen Cross-Organ DEOPT_BAILOUT / POST_COMMIT_DEOPT payload."""
        step_idx = int(failed_step_index) if failed_step_index is not None else 0
        deopt_code = evaluate_deopt_disposition(step_idx, commit_point_index)
        non_replay = deopt_code == "POST_COMMIT_DEOPT"

        abort_tracking_error: str | None = None
        try:
            self.abort_tracker.record_abort(time.monotonic())
        except Exception as exc:
            abort_tracking_error = str(exc)
            logger.warning(
                "Failed to record abort for skill %s: %s",
                skill_id,
                exc,
            )

        payload: dict[str, Any] = {
            "event": "smartscript.deopt_bailout",
            "skill_id": skill_id,
            "version": version,
            "deopt_code": deopt_code,
            "failed_assertion": failed_assertion,
            "stdout_excerpt": stdout_excerpt[:512],
            "stderr_excerpt": stderr_excerpt[:512],
            "health_transition": health_transition,
            "consecutive_failures": consecutive_failures,
            "system2_fallback": True,
            "fallback_triggered": True,
            "non_replay": non_replay,
        }
        if abort_tracking_error is not None:
            payload["abort_tracking_error"] = abort_tracking_error
        if non_replay:
            try:
                nr = build_non_replay_receipt(
                    skill_id=skill_id,
                    version=version,
                    failed_step_index=step_idx,
                    commit_point_index=commit_point_index,
                    reason=failed_assertion,
                    executed_steps=executed_steps,
                )
                if isinstance(nr, dict):
                    payload["non_replay_receipt"] = nr
            except Exception as exc:
                logger.warning(
                    "Failed to build non-replay receipt for skill %s: %s",
                    skill_id,
                    exc,
                )
                payload["non_replay_receipt_error"] = str(exc)

        falsifying_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        _append_rsi_deopt_event(
            self.store.store_dir,
            skill_id=skill_id,
            deopt_code=deopt_code,
            failed_assertion=failed_assertion,
            stderr_excerpt=stderr_excerpt,
            falsifying_receipt=falsifying_hash,
            repo_root=repo_root,
        )
        return payload

    def _make_failure_receipt(
        self,
        *,
        skill_id: str,
        version: int,
        workflow_name: str,
        fallback_reason: str,
        t_start: float,
        dry_run: bool = False,
        failed_step_index: int | None = None,
        error_details: dict[str, Any] | None = None,
        step_outputs: list[dict[str, Any]] | None = None,
        outputs: dict[str, Any] | None = None,
        tokens_used: int = 0,
        execution_id: str | None = None,
        parent_event_id: str | None = None,
        provenance: str | None = None,
        ledger_path: Path | str | None = None,
        deopt_payload: dict[str, Any] | None = None,
    ) -> SmartScriptExecutionReceipt:
        receipt = SmartScriptExecutionReceipt(
            receipt_id=uuid.uuid4().hex,
            timestamp_utc=_utc_now_iso(),
            skill_id=skill_id,
            version=version,
            workflow_name=workflow_name,
            execution_mode="dry_run" if dry_run else "system2_fallback",
            hit_or_miss="dry_run" if dry_run else "miss",
            success=False,
            healed=False,
            healed_to_version=None,
            fallback_to_system2=not dry_run,
            fallback_reason=fallback_reason,
            failed_step_index=failed_step_index,
            error_details=error_details,
            step_outputs=step_outputs or [],
            outputs=outputs or {},
            latency_ms=(time.perf_counter() - t_start) * 1000.0,
            tokens_used=tokens_used,
            baseline_tokens_saved=0,
            execution_id=execution_id,
            parent_event_id=parent_event_id,
            provenance=provenance,
            ledger_path=str(ledger_path) if ledger_path is not None else str(self.ledger_path),
            tokens_saved_est=0,
            deopt_payload=deopt_payload,
        )
        return self._record_receipt(
            receipt,
            execution_id=execution_id,
            parent_event_id=parent_event_id,
            provenance=provenance,
            ledger_path=ledger_path,
        )

    def run(
        self,
        skill_id: str,
        inputs: dict[str, Any],
        *,
        version: int | None = None,
        auto_heal: bool = False,
        dry_run: bool = False,
        execution_id: str | None = None,
        provenance: str | None = None,
        ledger_path: Path | str | None = None,
        require_live_provenance: bool = True,
        repo_root: Path | str | None = None,
    ) -> SmartScriptExecutionReceipt:
        """Execute a compiled SmartScript through the full guarded pipeline."""
        t_start = time.perf_counter()
        exec_id = execution_id or uuid.uuid4().hex
        target_ledger = Path(ledger_path) if ledger_path is not None else self.ledger_path

        def record_invocation() -> str:
            invoke_kwargs: dict[str, Any] = {
                "capability_id": skill_id,
                "state": "invoked",
                "kind": "smartscript",
                "detail": {"version": version},
                "execution_id": exec_id,
            }
            if provenance is not None:
                invoke_kwargs["provenance"] = provenance
            invoked_ev = emit_capability_ledger_event(target_ledger, **invoke_kwargs)
            return invoked_ev["event_id"]

        def record_execution() -> str:
            event = emit_capability_ledger_event(
                target_ledger,
                capability_id=manifest.skill_id,
                state="executed",
                kind="smartscript",
                detail={"version": manifest.version},
                execution_id=exec_id,
                parent_event_id=invoked_event_id,
                provenance=effective_provenance,
            )
            return event["event_id"]

        # Distinguish planner dry_run (skip step execution) from typed skill input
        # dry_run=True (e.g. fleet/stack packs forwarding dry_run=True to preview
        # handlers). Neither may emit live ledger events, earn savings, or
        # promote skill health.
        plan_dry_run = bool(dry_run)
        raw_input_dry_run = isinstance(inputs, dict) and inputs.get("dry_run") is True
        is_dry_run = plan_dry_run or raw_input_dry_run
        is_jit = skill_id.lower().startswith("jit-")

        # 1. Load manifest & script BEFORE deciding live invocation so schema-default
        #    dry_run=True previews never emit live ledger events.
        try:
            manifest, manifest_path, script_path = self.store.load_manifest(skill_id, version)
            if manifest.skill_id != skill_id:
                raise ValueError("manifest skill_id does not match requested skill")
        except (FileNotFoundError, ValueError) as exc:
            load_invoked_id = None if is_dry_run or is_jit else record_invocation()
            return self._make_failure_receipt(
                skill_id=skill_id,
                version=int(version) if version is not None else 0,
                workflow_name=skill_id,
                fallback_reason="load_failed",
                t_start=t_start,
                dry_run=is_dry_run,
                error_details={"message": f"{type(exc).__name__}: {exc}"},
                execution_id=exec_id,
                parent_event_id=load_invoked_id,
                provenance=provenance,
                ledger_path=target_ledger,
            )

        schema_default_dry_run = False
        if not (isinstance(inputs, dict) and "dry_run" in inputs):
            for spec in (manifest.input_schema or ()):
                if getattr(spec, "name", None) == "dry_run" and getattr(spec, "default", None) is True:
                    schema_default_dry_run = True
                    break
        input_dry_run = raw_input_dry_run or schema_default_dry_run
        is_dry_run = plan_dry_run or input_dry_run

        # Ordinary skills count preflight attempts. JIT requires a live step.
        invoked_event_id = None if is_dry_run or is_jit else record_invocation()

        preflight_failure = partial(
            self._make_failure_receipt,
            dry_run=is_dry_run,
            t_start=t_start,
            execution_id=exec_id,
            parent_event_id=invoked_event_id,
            provenance=provenance,
            ledger_path=target_ledger,
        )

        # 1b. A pinned version may run for shadow verification, but cannot
        # update the active version's health. Both status vetoes still apply.
        sdir = self.store.skill_dir(skill_id)

        health_target = (sdir, manifest.version if version is None else None)
        state, health = _dispatch_state(*health_target)
        if state not in _RUNNABLE_HEALTH_STATES:
            return preflight_failure(
                skill_id=skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason=f"health_{state}",
                error_details={
                    "health_state": state,
                    "consecutive_failures": health.get("consecutive_failures", 0),
                    "last_failure_reason": health.get("last_failure_reason", ""),
                },
            )
        half_open_probe = (
            not is_dry_run
            and state == "degraded"
            and is_half_open_probe_due(health)
        )
        if half_open_probe:
            try:
                with _health_lock(sdir):
                    cur_health = _read_state_file(sdir / "health.json")
                    cur_health["half_open_probe"] = True
                    cur_health["last_probe_utc"] = _utc_now_iso()
                    _atomic_write_json(sdir / "health.json", cur_health)
            except OSError:
                pass

        # 1c. Enforce NC-RSI-2: reject PROVENANCE_SYNTHETIC for live execution
        effective_provenance = provenance or manifest.provenance
        if (require_live_provenance or is_jit) and (
            manifest.provenance == PROVENANCE_SYNTHETIC
            or provenance == PROVENANCE_SYNTHETIC
        ):
            return preflight_failure(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="synthetic_provenance_rejected",
                error_details={
                    "policy": "NC-RSI-2",
                    "manifest_provenance": manifest.provenance,
                    "run_provenance": provenance,
                },
                provenance=effective_provenance,
            )

        step_effects = [classify_step_effect(s) for s in manifest.steps]
        commit_point_index = compute_commit_point_index(manifest.steps)

        # 2. Check enabled and rollback_disabled
        if not manifest.enabled:
            return preflight_failure(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="skill_disabled",
            )
        if manifest.rollback_disabled:
            return preflight_failure(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="rollback_disabled",
                error_details={"rollback_reason": manifest.rollback_reason},
            )

        # 3. Verify integrity (fail closed)
        ok, integrity_reason = manifest.verify_integrity(script_path)
        if not ok:
            return preflight_failure(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="integrity_failed",
                error_details={"reason": integrity_reason},
            )

        # 4. Validate typed inputs & regex patterns
        valid_inputs, effective_inputs, input_err = self._validate_inputs(manifest, inputs)
        if not valid_inputs:
            return preflight_failure(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="input_validation_failed",
                error_details={"reason": input_err},
            )
        if effective_inputs.get("dry_run") is True:
            input_dry_run = True
            is_dry_run = True

        # 5. Check preconditions
        pre_ctx: dict[str, Any] = {"inputs": effective_inputs, "outputs": {}}
        for cond in manifest.preconditions:
            cond_ok, cond_reason = _evaluate_condition(cond, pre_ctx)
            if not cond_ok:
                return preflight_failure(
                    skill_id=manifest.skill_id,
                    version=manifest.version,
                    workflow_name=manifest.workflow_name,
                    fallback_reason="precondition_failed",
                    error_details={"reason": cond_reason, "field_path": cond.field_path},
                )

        def _supports_preview_execution(m: SmartScriptManifest) -> bool:
            declares_dry_run = any(
                getattr(spec, "name", None) == "dry_run" for spec in (m.input_schema or ())
            )
            if not declares_dry_run or not m.steps:
                return False
            for st in m.steps:
                serialized = json.dumps(st.params, default=str)
                if (
                    "{{dry_run}}" not in serialized
                    and "{{inputs.dry_run}}" not in serialized
                    and "{dry_run}" not in serialized
                    and "{inputs.dry_run}" not in serialized
                ):
                    return False
            return True

        if plan_dry_run or (is_dry_run and not _supports_preview_execution(manifest)):
            planned_steps: list[dict[str, Any]] = []
            for step in manifest.steps:
                context: dict[str, Any] = {
                    "inputs": effective_inputs,
                    "outputs": {},
                    "steps": [],
                }
                if step.when is not None:
                    when_ok, _ = _evaluate_condition(step.when, context)
                    if not when_ok:
                        planned_steps.append(
                            {
                                "step_index": step.step_index,
                                "skipped": True,
                                "kind": step.step_kind,
                            }
                        )
                        continue
                try:
                    resolved_params = self.render_step_params(
                        step.params,
                        effective_inputs,
                        [],
                        defer_unresolved_steps=True,
                    )
                except (KeyError, IndexError) as exc:
                    return preflight_failure(
                        skill_id=manifest.skill_id,
                        version=manifest.version,
                        workflow_name=manifest.workflow_name,
                        fallback_reason="template_render_failed",
                        failed_step_index=step.step_index,
                        error_details={"message": f"{type(exc).__name__}: {exc}"},
                    )
                planned_steps.append(
                    {
                        "step_index": step.step_index,
                        "skipped": False,
                        "kind": step.step_kind,
                        "params": resolved_params,
                    }
                )
            dry_receipt = SmartScriptExecutionReceipt(
                receipt_id=uuid.uuid4().hex,
                timestamp_utc=_utc_now_iso(),
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                execution_mode="dry_run",
                hit_or_miss="dry_run",
                success=True,
                healed=False,
                healed_to_version=None,
                fallback_to_system2=False,
                fallback_reason=None,
                failed_step_index=None,
                error_details=None,
                step_outputs=[],
                outputs={"dry_run": True, "planned_steps": planned_steps},
                latency_ms=(time.perf_counter() - t_start) * 1000.0,
                tokens_used=0,
                baseline_tokens_saved=0,
                tokens_saved_est=0,
            )
            return self._record_receipt(
                dry_receipt, execution_id=exec_id, provenance=effective_provenance,
                ledger_path=target_ledger,
            )

        # 5b. Enforce AG-RSI-1 non-empty steps before live execution
        if not manifest.steps:
            return preflight_failure(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="empty_steps_rejected",
                error_details={"policy": "AG-RSI-1", "reason": "manifest has zero steps"},
                provenance=effective_provenance,
            )

        # 6. Execute steps in order
        jit_root = _resolve_repo_root(self.store.store_dir, repo_root).resolve() if is_jit else None
        step_outputs: list[dict[str, Any]] = []
        aggregate_outputs: dict[str, Any] = {}
        total_tokens = 0

        for step_pos, step in enumerate(manifest.steps):
            context: dict[str, Any] = {
                "inputs": effective_inputs,
                "outputs": aggregate_outputs,
                "steps": step_outputs,
            }
            if is_jit:
                context["jit_root"] = jit_root
            if step.when is not None:
                when_ok, _ = _evaluate_condition(step.when, context)
                if not when_ok:
                    step_outputs.append(
                        {
                            "step_index": step.step_index,
                            "skipped": True,
                            "outputs": {},
                            "exit_code": 0,
                            "succeeded": True,
                        }
                    )
                    continue

            try:
                resolved_params = self.render_step_params(
                    step.params, effective_inputs, step_outputs
                )
            except (KeyError, IndexError) as exc:
                return preflight_failure(
                    skill_id=manifest.skill_id,
                    version=manifest.version,
                    workflow_name=manifest.workflow_name,
                    fallback_reason="template_render_failed",
                    failed_step_index=step.step_index,
                    error_details={"message": f"{type(exc).__name__}: {exc}"},
                    step_outputs=step_outputs,
                    outputs=aggregate_outputs,
                    tokens_used=total_tokens,
                    provenance=effective_provenance,
                )

            rendered_step = copy.deepcopy(step)
            rendered_step.params = resolved_params
            result = self.execute_step(rendered_step, resolved_params, context, health_target=health_target)
            # A failed spawn consumes a retry without starting a process.
            if is_jit and not is_dry_run and invoked_event_id is None and context.get("shell_started"):
                invoked_event_id = record_invocation()
            step_outputs.append(result)
            if result.get("health_veto"):
                return preflight_failure(
                    skill_id=skill_id, version=manifest.version, workflow_name=manifest.workflow_name,
                    fallback_reason=result["health_veto"], failed_step_index=step.step_index,
                    step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens,
                )
            total_tokens += int(result.get("tokens_used", 0))
            if isinstance(result.get("outputs"), dict):
                aggregate_outputs.update(result["outputs"])

            if not result.get("succeeded") and not step.optional:
                if is_dry_run:
                    return self._make_failure_receipt(
                        skill_id=manifest.skill_id,
                        version=manifest.version,
                        workflow_name=manifest.workflow_name,
                        fallback_reason="step_failed",
                        t_start=t_start,
                        dry_run=True,
                        failed_step_index=step.step_index,
                        error_details={
                            "exit_code": result.get("exit_code"),
                            "error_message": result.get("error_message", ""),
                            "stderr": result.get("stderr", ""),
                            "step_effect": (
                                step_effects[step.step_index]
                                if step.step_index < len(step_effects)
                                else None
                            ),
                        },
                        step_outputs=step_outputs,
                        outputs=aggregate_outputs,
                        tokens_used=total_tokens,
                        execution_id=exec_id,
                        parent_event_id=invoked_event_id,
                        provenance=effective_provenance,
                        ledger_path=target_ledger,
                    )

                failure_class = classify_execution_failure(
                    exit_code=(
                        int(result["exit_code"])
                        if result.get("exit_code") is not None
                        else None
                    ),
                    error_message=str(result.get("error_message", "")),
                    stderr=str(result.get("stderr", "")),
                    stdout=str(result.get("stdout", "")),
                    outputs=result.get("outputs") if isinstance(result.get("outputs"), Mapping) else None,
                    step_kind=step.step_kind,
                    skill_id=manifest.skill_id,
                    failed_step_index=step.step_index,
                    commit_point_index=commit_point_index,
                )

                if failure_class == FAILURE_CLASS_POST_COMMIT_NONFATAL:
                    warning_msg = str(
                        (result.get("outputs") or {}).get("partial_cleanup_warning")
                        or (result.get("outputs") or {}).get("error")
                        or result.get("stderr")
                        or result.get("error_message")
                        or "post_commit_nonfatal_cleanup_warning"
                    )
                    logger.warning(
                        "SmartScript %s step %s encountered POST_COMMIT_NONFATAL warning: %s",
                        manifest.skill_id,
                        step.step_index,
                        warning_msg,
                    )
                    result["exit_code"] = 0
                    result["succeeded"] = True
                    result["error_message"] = ""
                    if not isinstance(result.get("outputs"), dict):
                        result["outputs"] = {}
                    result["outputs"]["exit_code"] = 0
                    result["outputs"]["partial_cleanup_warning"] = warning_msg
                    result["outputs"]["post_commit_nonfatal"] = True
                    if not _is_trivial_noop_step(step, resolved_params):
                        result["baseline_tokens"] = max(0, int(step.avg_tokens_used))
                    aggregate_outputs.update(result["outputs"])
                    continue

                can_auto_heal = bool(auto_heal) and version is None and not is_dry_run
                active_healer = self.healer
                should_invoke_healer = (
                    can_auto_heal
                    and (not is_jit or context.get("shell_started"))
                )
                if active_healer is None and failure_class == FAILURE_CLASS_STRUCTURAL_DRIFT and should_invoke_healer:
                    from fractalpus.smartscripts.healer import SelfHealingEngine

                    active_healer = SelfHealingEngine()

                if should_invoke_healer and active_healer is not None:
                    from fractalpus.smartscripts.healer import StepFailureContext

                    failure_ctx = StepFailureContext(
                        skill_id=manifest.skill_id,
                        version=manifest.version,
                        failed_step_index=step.step_index,
                        failed_step=step,
                        resolved_params=resolved_params,
                        inputs=effective_inputs,
                        prior_step_outputs=list(step_outputs[:-1]),
                        exit_code=int(result.get("exit_code", 1)),
                        stdout=str(result.get("stdout", "")),
                        stderr=str(result.get("stderr", "")),
                        error_message=str(result.get("error_message", "")),
                        postcondition_violations=[],
                        jit_root=jit_root,
                    )
                    heal_result = active_healer.heal_and_resume(
                        self, manifest, failure_ctx, effective_inputs
                    )
                    total_tokens += int(getattr(heal_result, "tokens_used", 0) or 0)
                    if getattr(heal_result, "healed", False):
                        heal_step_outputs = list(getattr(heal_result, "step_outputs", []) or [])
                        combined_outputs = heal_step_outputs if heal_step_outputs else list(step_outputs)
                        healed_ver = getattr(heal_result, "new_version", None)
                        healed_mpath_raw = getattr(heal_result, "new_manifest_path", None)
                        target_ver = int(healed_ver) if healed_ver is not None else manifest.version
                        target_mpath = Path(healed_mpath_raw) if healed_mpath_raw else manifest_path
                        if _has_live_work(combined_outputs):
                            self._update_health_on_success(
                                manifest.skill_id,
                                target_ver,
                                manifest=None if healed_ver is not None else manifest,
                                manifest_path=target_mpath,
                            )
                        healed_receipt = SmartScriptExecutionReceipt(
                            receipt_id=uuid.uuid4().hex,
                            timestamp_utc=_utc_now_iso(),
                            skill_id=manifest.skill_id,
                            version=manifest.version,
                            workflow_name=manifest.workflow_name,
                            execution_mode="system1_healed",
                            hit_or_miss="healed",
                            success=True,
                            healed=True,
                            healed_to_version=getattr(heal_result, "new_version", None),
                            fallback_to_system2=False,
                            fallback_reason=None,
                            failed_step_index=None,
                            error_details=None,
                            step_outputs=combined_outputs,
                            outputs=copy.deepcopy(getattr(heal_result, "outputs", {})),
                            latency_ms=(time.perf_counter() - t_start) * 1000.0,
                            tokens_used=total_tokens,
                        )
                        return self._record_receipt(
                            healed_receipt,
                            execution_id=exec_id,
                            parent_event_id=record_execution(),
                            provenance=effective_provenance,
                            ledger_path=target_ledger,
                        )
                    if auto_heal and self.healer is not None:
                        heal_reason = (
                            getattr(heal_result, "error_message", "")
                            or getattr(heal_result, "repair_reason", "")
                            or "heal_failed"
                        )
                        self._update_health_on_failure(
                            manifest.skill_id,
                            manifest.version,
                            str(heal_reason),
                            manifest=manifest,
                            manifest_path=manifest_path,
                            failure_class=failure_class,
                            exit_code=(
                                int(result["exit_code"])
                                if result.get("exit_code") is not None
                                else None
                            ),
                            stderr=str(result.get("stderr", "")),
                            stdout=str(result.get("stdout", "")),
                            outputs=result.get("outputs") if isinstance(result.get("outputs"), Mapping) else None,
                            step_kind=step.step_kind,
                            step_timeout_s=step.timeout_s,
                        )
                        return self._make_failure_receipt(
                            skill_id=manifest.skill_id,
                            version=manifest.version,
                            workflow_name=manifest.workflow_name,
                            fallback_reason=str(heal_reason),
                            t_start=t_start,
                            failed_step_index=step.step_index,
                            error_details={
                                "error_message": result.get("error_message", ""),
                                "heal_reason": str(heal_reason),
                                "failure_class": failure_class,
                            },
                            step_outputs=step_outputs,
                            outputs=aggregate_outputs,
                            tokens_used=total_tokens,
                            execution_id=exec_id,
                            parent_event_id=invoked_event_id,
                            provenance=effective_provenance,
                            ledger_path=target_ledger,
                        )

                health_transition, consecutive_failures, _ = self._update_health_on_failure(
                    manifest.skill_id,
                    manifest.version,
                    str(result.get("error_message", "step_failed")),
                    manifest=manifest,
                    manifest_path=manifest_path,
                    failure_class=failure_class,
                    exit_code=(
                        int(result["exit_code"])
                        if result.get("exit_code") is not None
                        else None
                    ),
                    stderr=str(result.get("stderr", "")),
                    stdout=str(result.get("stdout", "")),
                    outputs=result.get("outputs") if isinstance(result.get("outputs"), Mapping) else None,
                    step_kind=step.step_kind,
                    step_timeout_s=step.timeout_s,
                )

                return self._make_failure_receipt(
                    skill_id=manifest.skill_id,
                    version=manifest.version,
                    workflow_name=manifest.workflow_name,
                    fallback_reason="step_failed",
                    t_start=t_start,
                    failed_step_index=step.step_index,
                    error_details={
                        "exit_code": result.get("exit_code"),
                        "error_message": result.get("error_message", ""),
                        "stderr": result.get("stderr", ""),
                        "failure_class": failure_class,
                        "step_effect": (
                            step_effects[step.step_index]
                            if step.step_index < len(step_effects)
                            else None
                        ),
                    },
                    step_outputs=step_outputs,
                    outputs=aggregate_outputs,
                    tokens_used=total_tokens,
                    execution_id=exec_id,
                    parent_event_id=invoked_event_id,
                    provenance=effective_provenance,
                    ledger_path=target_ledger,
                    deopt_payload=self._emit_deopt_bailout(
                        skill_id=manifest.skill_id,
                        version=manifest.version,
                        failed_step_index=step.step_index,
                        commit_point_index=commit_point_index,
                        failed_assertion=str(result.get("error_message", "step_failed")),
                        stdout_excerpt=str(result.get("stdout", "")),
                        stderr_excerpt=str(result.get("stderr", "")),
                        health_transition=health_transition,
                        consecutive_failures=consecutive_failures,
                        manifest=manifest,
                        repo_root=repo_root,
                        executed_steps=manifest.steps[: step_pos + 1],
                    ),
                )

        if not _has_non_skipped_live_step(step_outputs):
            return preflight_failure(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="no_live_steps_executed",
                step_outputs=step_outputs,
                outputs=aggregate_outputs,
                tokens_used=total_tokens,
                provenance=effective_provenance,
            )
        if not _has_live_work(step_outputs):
            return preflight_failure(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="trivial_noop_step_rejected",
                error_details={"policy": "AG-RSI-1"},
                step_outputs=step_outputs,
                outputs=aggregate_outputs,
                tokens_used=total_tokens,
                provenance=effective_provenance,
            )
        if is_jit and not is_dry_run and invoked_event_id is None:
            return self._make_failure_receipt(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="no_steps_executed",
                t_start=t_start,
                step_outputs=step_outputs,
                execution_id=exec_id,
                ledger_path=target_ledger,
            )

        executed_event_id = None if is_dry_run else record_execution()

        # 7. Check postconditions
        post_ctx: dict[str, Any] = {
            "inputs": effective_inputs,
            "outputs": aggregate_outputs,
            "steps": step_outputs,
        }
        violations: list[str] = []
        for cond in manifest.postconditions:
            cond_ok, cond_reason = _evaluate_condition(cond, post_ctx)
            if not cond_ok:
                violations.append(cond_reason)

        if violations:
            if is_dry_run:
                return self._make_failure_receipt(
                    skill_id=manifest.skill_id,
                    version=manifest.version,
                    workflow_name=manifest.workflow_name,
                    fallback_reason="postcondition_failed",
                    t_start=t_start,
                    dry_run=True,
                    error_details={"violations": violations},
                    step_outputs=step_outputs,
                    outputs=aggregate_outputs,
                    tokens_used=total_tokens,
                    execution_id=exec_id,
                    parent_event_id=executed_event_id or invoked_event_id,
                    provenance=effective_provenance,
                    ledger_path=target_ledger,
                )
            if auto_heal and version is None and self.healer is not None and manifest.steps:
                from fractalpus.smartscripts.healer import StepFailureContext

                last_step = manifest.steps[-1]
                failure_ctx = StepFailureContext(
                    skill_id=manifest.skill_id,
                    version=manifest.version,
                    failed_step_index=last_step.step_index,
                    failed_step=last_step,
                    resolved_params=last_step.params,
                    inputs=effective_inputs,
                    prior_step_outputs=list(step_outputs[:-1]),
                    exit_code=0,
                    stdout="",
                    stderr="; ".join(violations),
                    error_message="postcondition_failed",
                    postcondition_violations=violations,
                    jit_root=jit_root,
                )
                heal_result = self.healer.heal_and_resume(
                    self, manifest, failure_ctx, effective_inputs
                )
                total_tokens += int(getattr(heal_result, "tokens_used", 0) or 0)
                if getattr(heal_result, "healed", False):
                    healed_step_outputs = list(getattr(heal_result, "step_outputs", step_outputs))
                    healed_ver = getattr(heal_result, "new_version", None)
                    healed_mpath_raw = getattr(heal_result, "new_manifest_path", None)
                    target_ver = int(healed_ver) if healed_ver is not None else manifest.version
                    target_mpath = Path(healed_mpath_raw) if healed_mpath_raw else manifest_path
                    if _has_live_work(healed_step_outputs):
                        self._update_health_on_success(
                            manifest.skill_id,
                            target_ver,
                            manifest=None if healed_ver is not None else manifest,
                            manifest_path=target_mpath,
                        )
                    healed_receipt = SmartScriptExecutionReceipt(
                        receipt_id=uuid.uuid4().hex,
                        timestamp_utc=_utc_now_iso(),
                        skill_id=manifest.skill_id,
                        version=manifest.version,
                        workflow_name=manifest.workflow_name,
                        execution_mode="system1_healed",
                        hit_or_miss="healed",
                        success=True,
                        healed=True,
                        healed_to_version=getattr(heal_result, "new_version", None),
                        fallback_to_system2=False,
                        fallback_reason=None,
                        failed_step_index=None,
                        error_details=None,
                        step_outputs=healed_step_outputs,
                        outputs=copy.deepcopy(getattr(heal_result, "outputs", aggregate_outputs)),
                        latency_ms=(time.perf_counter() - t_start) * 1000.0,
                        tokens_used=total_tokens,
                        execution_id=exec_id,
                        parent_event_id=executed_event_id,
                        provenance=effective_provenance,
                        ledger_path=str(target_ledger),
                    )
                    return self._record_receipt(
                        healed_receipt,
                        execution_id=exec_id,
                        parent_event_id=executed_event_id,
                        provenance=effective_provenance,
                        ledger_path=target_ledger,
                    )

            postcond_msg = f"postcondition_failed: {'; '.join(violations)}"
            health_transition, consecutive_failures, _ = self._update_health_on_failure(
                manifest.skill_id,
                manifest.version,
                postcond_msg,
                manifest=manifest,
                manifest_path=manifest_path,
            )
            deopt_payload = self._emit_deopt_bailout(
                skill_id=manifest.skill_id,
                version=manifest.version,
                failed_step_index=manifest.steps[-1].step_index if manifest.steps else 0,
                commit_point_index=commit_point_index,
                failed_assertion=postcond_msg,
                stdout_excerpt="",
                stderr_excerpt="; ".join(violations),
                health_transition=health_transition,
                consecutive_failures=consecutive_failures,
                manifest=manifest,
                repo_root=repo_root,
                executed_steps=manifest.steps,
            )
            return self._make_failure_receipt(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="postcondition_failed",
                t_start=t_start,
                error_details={"violations": violations},
                step_outputs=step_outputs,
                outputs=aggregate_outputs,
                tokens_used=total_tokens,
                execution_id=exec_id,
                parent_event_id=executed_event_id or invoked_event_id,
                provenance=effective_provenance,
                ledger_path=target_ledger,
                deopt_payload=deopt_payload,
            )

        # 8. Success receipt
        if not is_dry_run:
            self._update_health_on_success(
                manifest.skill_id,
                manifest.version,
                manifest=manifest,
                manifest_path=manifest_path,
            )
        receipt = SmartScriptExecutionReceipt(
            receipt_id=uuid.uuid4().hex,
            timestamp_utc=_utc_now_iso(),
            skill_id=manifest.skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            execution_mode="dry_run" if is_dry_run else "system1",
            hit_or_miss="dry_run" if is_dry_run else "hit",
            success=True,
            healed=False,
            healed_to_version=None,
            fallback_to_system2=False,
            fallback_reason=None,
            failed_step_index=None,
            error_details=None,
            step_outputs=step_outputs,
            outputs=aggregate_outputs,
            latency_ms=(time.perf_counter() - t_start) * 1000.0,
            tokens_used=total_tokens,
            provenance=effective_provenance,
        )
        return self._record_receipt(
            receipt,
            execution_id=exec_id,
            parent_event_id=executed_event_id,
            provenance=effective_provenance,
            ledger_path=target_ledger,
        )

    def run_canary_recovery(
        self,
        *,
        repo_root: Path | str | None = None,
        heal: bool = True,
        skill_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Run deterministic SmartScriptCanary recovery against this runtime's store."""
        from fractalpus.smartscripts.canary import run_smartscript_canary

        root = _resolve_repo_root(self.store.store_dir, repo_root)
        return run_smartscript_canary(
            root,
            store_dir=self.store.store_dir,
            heal=heal,
            skill_ids=skill_ids,
        )

    def get_stats(self) -> dict[str, Any]:
        """Compute aggregate execution statistics from ``receipt_log_path``."""
        zeros: dict[str, Any] = {
            "total_runs": 0,
            "successful_runs": 0,
            "system1_hits": 0,
            "system1_hit_rate": 0.0,
            "heals_performed": 0,
            "fallbacks": 0,
            "avg_latency_ms": 0.0,
            "tokens_used": 0,
            "baseline_tokens_saved": 0,
        }
        if not self.receipt_log_path.is_file():
            return zeros

        total_runs = 0
        successful_runs = 0
        system1_hits = 0
        heals_performed = 0
        fallbacks = 0
        total_latency_ms = 0.0
        tokens_used = 0
        baseline_tokens_saved = 0

        with self.receipt_log_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                data = json.loads(line)
                if data.get("execution_mode") == "dry_run" or data.get("hit_or_miss") == "dry_run":
                    continue
                total_runs += 1
                if data.get("success"):
                    successful_runs += 1
                if data.get("hit_or_miss") == "hit":
                    system1_hits += 1
                if data.get("healed"):
                    heals_performed += 1
                if data.get("fallback_to_system2"):
                    fallbacks += 1
                total_latency_ms += float(data.get("latency_ms", 0.0))
                tokens_used += int(data.get("tokens_used", 0))
                baseline_tokens_saved += int(data.get("baseline_tokens_saved", 0))

        if total_runs == 0:
            return zeros

        return {
            "total_runs": total_runs,
            "successful_runs": successful_runs,
            "system1_hits": system1_hits,
            "system1_hit_rate": system1_hits / total_runs,
            "heals_performed": heals_performed,
            "fallbacks": fallbacks,
            "avg_latency_ms": total_latency_ms / total_runs,
            "tokens_used": tokens_used,
            "baseline_tokens_saved": baseline_tokens_saved,
        }

    def verify_deterministic_replay(
        self,
        skill_id: str,
        inputs: dict[str, Any] | None = None,
        *,
        expected_outputs: dict[str, Any] | None = None,
        ledger_path: Path | str | None = None,
        provenance: str | None = None,
        require_live_provenance: bool = True,
    ) -> dict[str, Any]:
        """Run ``skill_id`` deterministically, verify outputs, and record ledger events."""
        target_ledger = Path(ledger_path) if ledger_path is not None else self.ledger_path
        exec_id = uuid.uuid4().hex
        self._last_effective_event_id = None
        replay_inputs = dict(inputs or {})
        effective_replay_dry_run = replay_inputs.get("dry_run") is True
        if not effective_replay_dry_run and "dry_run" not in replay_inputs:
            try:
                loaded_manifest, _, _ = self.store.load_manifest(skill_id)
                for spec in (loaded_manifest.input_schema or ()):
                    if getattr(spec, "name", None) == "dry_run" and getattr(spec, "default", None) is True:
                        effective_replay_dry_run = True
                        break
            except (FileNotFoundError, ValueError):
                pass
        if effective_replay_dry_run:
            return {
                "skill_id": skill_id,
                "execution_id": exec_id,
                "verified": False,
                "succeeded": False,
                "outputs_match": False,
                "receipt_id": None,
                "outputs": {},
                "ledger_path": str(target_ledger),
                "reason": "dry_run_not_allowed_for_replay_verification",
            }
        receipt = self.run(
            skill_id,
            replay_inputs,
            auto_heal=False,
            dry_run=False,
            execution_id=exec_id,
            provenance=provenance,
            ledger_path=target_ledger,
            require_live_provenance=require_live_provenance,
        )
        is_live_executed = (
            receipt.execution_mode != "dry_run"
            and _has_live_work(receipt.step_outputs)
        )
        succeeded = bool(receipt.success) and is_live_executed
        if expected_outputs is None:
            outputs_match = True
        else:
            outputs_match = all(
                k in receipt.outputs and receipt.outputs[k] == v
                for k, v in expected_outputs.items()
            )
        effective_event_id = getattr(self, "_last_effective_event_id", None)
        verified = succeeded and outputs_match and (effective_event_id is not None)
        if verified:
            verified_provenance = receipt.provenance or provenance
            verified_kwargs: dict[str, Any] = {
                "capability_id": skill_id,
                "state": "verified",
                "kind": "smartscript",
                "execution_id": exec_id,
                "parent_event_id": effective_event_id,
                "detail": {
                    "mode": "deterministic_replay",
                    "receipt_id": receipt.receipt_id,
                },
            }
            if verified_provenance is not None:
                verified_kwargs["provenance"] = verified_provenance
            emit_capability_ledger_event(target_ledger, **verified_kwargs)
        return {
            "skill_id": skill_id,
            "execution_id": exec_id,
            "verified": verified,
            "succeeded": succeeded,
            "outputs_match": outputs_match,
            "receipt_id": receipt.receipt_id,
            "outputs": copy.deepcopy(receipt.outputs),
            "ledger_path": str(target_ledger),
        }


# ---------------------------------------------------------------------------
# Module-level lifecycle helpers
# ---------------------------------------------------------------------------


def update_capability_index(
    store_dir: Path | str,
    *,
    fractalpus_version: str = "3.1.0",
) -> dict[str, Any]:
    """Rebuild `<store_dir>/capability_index.json` via canonical compiler helper."""
    index_path = refresh_capability_index(
        store_dir,
        fractalpus_version=fractalpus_version,
    )
    return json.loads(index_path.read_text(encoding="utf-8"))


def shadow_verify_skill(
    skill_id: str,
    *,
    store_dir: Path | str = ".ops/smartscripts",
    version: int | None = None,
    fixtures: list[dict[str, Any]] | None = None,
    auto_activate: bool = False,
    allow_synthetic: bool = False,
    check_shadowing: bool = True,
) -> dict[str, Any]:
    """Validate a SmartScript against AG-RSI-1 and NC-RSI-2 before activation."""
    root = Path(store_dir)
    store = SmartScriptStore(root, include_builtin=False)
    try:
        manifest, _, script_path = store.load_manifest(skill_id, version)
    except (FileNotFoundError, ValueError) as exc:
        return {"skill_id": skill_id, "verified": False, "reason": f"load_failed: {exc}"}

    ok, integrity_reason = manifest.verify_integrity(script_path)
    if not ok:
        return {"skill_id": skill_id, "verified": False, "reason": f"integrity_failed: {integrity_reason}"}

    # NC-RSI-2: reject synthetic provenance unless explicitly allowed
    if not allow_synthetic and manifest.provenance == PROVENANCE_SYNTHETIC:
        return {
            "skill_id": skill_id,
            "verified": False,
            "reason": "synthetic_provenance_rejected",
            "policy": "NC-RSI-2",
        }

    # AG-RSI-1: reject steps < 2, trivial no-op commands, or missing pre/postconditions
    if len(manifest.steps) < 2:
        return {
            "skill_id": skill_id,
            "verified": False,
            "reason": "insufficient_steps",
            "policy": "AG-RSI-1",
            "step_count": len(manifest.steps),
        }
    if any(_is_trivial_noop_step(s, s.params if isinstance(s.params, dict) else {}) for s in manifest.steps):
        return {
            "skill_id": skill_id,
            "verified": False,
            "reason": "trivial_noop_step_rejected",
            "policy": "AG-RSI-1",
        }
    if not manifest.preconditions or not manifest.postconditions:
        return {
            "skill_id": skill_id,
            "verified": False,
            "reason": "missing_pre_or_postconditions",
            "policy": "AG-RSI-1",
        }

    if check_shadowing:
        try:
            from .fleet_ops import FLEET_SKILL_IDS

            if skill_id in FLEET_SKILL_IDS:
                return {
                    "skill_id": skill_id,
                    "verified": False,
                    "reason": "shadows_builtin_fleet_skill",
                }
        except ImportError:
            pass

    fixture_results: list[dict[str, Any]] = []
    if fixtures:
        rt = SmartScriptRuntime(root)
        for idx, fx in enumerate(fixtures):
            fx_inputs = fx.get("inputs", {}) if isinstance(fx, dict) else {}
            fx_expected = fx.get("expected_outputs") if isinstance(fx, dict) else None
            rec = rt.run(
                skill_id,
                fx_inputs,
                version=manifest.version,
                auto_heal=False,
                dry_run=False,
                provenance=manifest.provenance,
            )
            matched = (
                bool(rec.success)
                and not bool(rec.healed)
                and rec.version == manifest.version
                and (
                    fx_expected is None
                    or all(k in rec.outputs and rec.outputs[k] == v for k, v in fx_expected.items())
                )
            )
            fixture_results.append({"index": idx, "passed": matched, "receipt_id": rec.receipt_id})
            if not matched:
                return {
                    "skill_id": skill_id,
                    "version": manifest.version,
                    "verified": False,
                    "reason": f"fixture_{idx}_failed",
                    "fixtures": fixture_results,
                }

    if auto_activate:
        sdir = store.skill_dir(skill_id)
        active_path = sdir / "active.json"
        existing: dict[str, Any] = {}
        if active_path.is_file():
            try:
                existing = json.loads(active_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = {}
        prev_v = existing.get("active_version")
        versions = sorted(set(_discover_versions(sdir)) | set(existing.get("versions", [])) | {manifest.version})
        updated: dict[str, Any] = {
            **existing,
            "skill_id": skill_id,
            "active_version": manifest.version,
            "previous_version": prev_v if prev_v != manifest.version else existing.get("previous_version"),
            "versions": versions,
            "health_state": "healthy",
            "consecutive_failures": 0,
        }
        _atomic_write_json(active_path, updated)
        update_capability_index(root)

    return {
        "skill_id": skill_id,
        "version": manifest.version,
        "verified": True,
        "reason": "ok",
        "auto_activated": auto_activate,
        "fixtures": fixture_results,
    }


def retire_skill(
    skill_id: str,
    *,
    store_dir: Path | str = ".ops/smartscripts",
    reason: str = "",
) -> dict[str, Any]:
    """Mark a skill as retired, persist `health.json`, and strip it from `capability_index.json`."""
    root = Path(store_dir)
    store = SmartScriptStore(root, include_builtin=False)
    sdir = store.skill_dir(skill_id)
    if not sdir.is_dir():
        return {"skill_id": skill_id, "retired": False, "reason": "skill_not_found"}

    with _health_lock(sdir):
        health = _read_state_file(sdir / "health.json")
        health.update(
            {
                "skill_id": skill_id,
                "health_state": "retired",
                "degraded": True,
                "retired_reason": reason,
                "retired_utc": _utc_now_iso(),
            }
        )
        _atomic_write_json(sdir / "health.json", health)

        active_path = sdir / "active.json"
        if active_path.is_file():
            try:
                active_data = json.loads(active_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                active_data = {"skill_id": skill_id}
            active_data["health_state"] = "retired"
            _atomic_write_json(active_path, active_data)

        update_capability_index(root)
    return {"skill_id": skill_id, "retired": True, "reason": reason}


def get_skill_status(
    skill_id: str | None = None,
    *,
    store_dir: Path | str = ".ops/smartscripts",
) -> dict[str, Any]:
    """Return status dict for a single skill or all skills in `store_dir`."""
    root = Path(store_dir)
    store = SmartScriptStore(root, include_builtin=False)
    if skill_id is not None:
        sdir = store.skill_dir(skill_id)
        if not sdir.is_dir():
            return {"skill_id": skill_id, "exists": False}
        with _health_lock(sdir):
            state, health, active_data = _health_snapshot(sdir)
        return {
            "skill_id": skill_id,
            "exists": True,
            "active_version": active_data.get("active_version"),
            "previous_version": active_data.get("previous_version"),
            "versions": _discover_versions(sdir),
            "health_state": state,
            "consecutive_failures": int(health.get("consecutive_failures", 0)),
            "degraded": bool(health.get("degraded", False)),
        }

    skills = [
        get_skill_status(str(s["skill_id"]), store_dir=root)
        for s in store.list_skills()
    ]
    return {"store_dir": str(root), "count": len(skills), "skills": skills}
