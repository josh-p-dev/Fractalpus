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

import copy
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from fractalpus.skill_compiler import (
    SkillCondition,
    _evaluate_condition,
    _matches_param_type,
    _strict_equal,
    _utc_now_iso,
)
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    validate_step_safety,
)
from fractalpus.smartscripts.recorder import (
    atomic_append_jsonl,
    emit_capability_ledger_event,
)

if TYPE_CHECKING:
    from fractalpus.smartscripts.healer import SelfHealingEngine

__all__ = [
    "SmartScriptStore",
    "SmartScriptExecutionReceipt",
    "SmartScriptRuntime",
]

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
                    "provenance": "",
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
        manifest = SmartScriptManifest.load(manifest_path)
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

    def to_dict(self) -> dict[str, Any]:
        return {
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
        }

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
    ) -> dict[str, Any]:
        """Execute a single ``SmartScriptStep`` safely with bounded retries."""
        ok, reason = validate_step_safety(step)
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

        if step.step_kind == "shell":
            argv = resolved_params.get("argv")
            if (
                not isinstance(argv, list)
                or len(argv) == 0
                or not all(isinstance(arg, str) for arg in argv)
            ):
                msg = "shell step requires non-empty list of string argv"
                return {
                    "step_index": step.step_index,
                    "step_kind": step.step_kind,
                    "action": step.action,
                    "exit_code": 1,
                    "stdout": "",
                    "stderr": msg,
                    "outputs": {},
                    "latency_ms": 0.0,
                    "tokens_used": 0,
                    "succeeded": False,
                    "attempts": 0,
                    "error_message": f"unsafe step: {msg}",
                }

        max_retries = max(0, int(step.retry_max))
        backoff_s = max(0.0, float(step.retry_backoff_s))
        t_start = time.perf_counter()

        last_result: dict[str, Any] = {}
        attempts = 0
        for attempt_idx in range(max_retries + 1):
            attempts = attempt_idx + 1
            last_result = self._execute_step_once(step, resolved_params, context)
            if last_result.get("succeeded"):
                break
            if attempt_idx < max_retries and backoff_s > 0.0:
                time.sleep(backoff_s)

        last_result["latency_ms"] = (time.perf_counter() - t_start) * 1000.0
        last_result["attempts"] = attempts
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
                )
                stdout = proc.stdout or ""
                stderr = proc.stderr or ""
                exit_code = int(proc.returncode)
                outputs = {"stdout": stdout, "stderr": stderr, "exit_code": exit_code}
                succeeded = exit_code == int(step.expected_exit_code)
                if not succeeded:
                    error_message = f"exit_code {exit_code} != expected {step.expected_exit_code}"
            except subprocess.TimeoutExpired as exc:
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
        self.receipt_log_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_append_jsonl(self.receipt_log_path, receipt.to_dict())
        if receipt.execution_mode != "dry_run" and receipt.success:
            target_ledger = Path(ledger_path) if ledger_path is not None else self.ledger_path
            detail: dict[str, Any] = {
                "receipt_id": receipt.receipt_id,
                "execution_mode": receipt.execution_mode,
                "version": receipt.version,
            }
            kwargs: dict[str, Any] = {
                "capability_id": receipt.skill_id,
                "state": "effective",
                "kind": "smartscript",
                "detail": detail,
            }
            if execution_id is not None:
                kwargs["execution_id"] = execution_id
            if parent_event_id is not None:
                kwargs["parent_event_id"] = parent_event_id
            if provenance is not None:
                kwargs["provenance"] = provenance
            ev = emit_capability_ledger_event(target_ledger, **kwargs)
            self._last_effective_event_id = ev.get("event_id")
        return receipt

    def _make_failure_receipt(
        self,
        *,
        skill_id: str,
        version: int,
        workflow_name: str,
        fallback_reason: str,
        t_start: float,
        failed_step_index: int | None = None,
        error_details: dict[str, Any] | None = None,
        step_outputs: list[dict[str, Any]] | None = None,
        outputs: dict[str, Any] | None = None,
        tokens_used: int = 0,
    ) -> SmartScriptExecutionReceipt:
        receipt = SmartScriptExecutionReceipt(
            receipt_id=uuid.uuid4().hex,
            timestamp_utc=_utc_now_iso(),
            skill_id=skill_id,
            version=version,
            workflow_name=workflow_name,
            execution_mode="system2_fallback",
            hit_or_miss="miss",
            success=False,
            healed=False,
            healed_to_version=None,
            fallback_to_system2=True,
            fallback_reason=fallback_reason,
            failed_step_index=failed_step_index,
            error_details=error_details,
            step_outputs=step_outputs or [],
            outputs=outputs or {},
            latency_ms=(time.perf_counter() - t_start) * 1000.0,
            tokens_used=tokens_used,
            baseline_tokens_saved=0,
        )
        return self._record_receipt(receipt)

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
    ) -> SmartScriptExecutionReceipt:
        """Execute a compiled SmartScript through the full guarded pipeline."""
        t_start = time.perf_counter()
        exec_id = execution_id or uuid.uuid4().hex
        target_ledger = Path(ledger_path) if ledger_path is not None else self.ledger_path

        invoked_event_id: str | None = None
        if not dry_run:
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
            invoked_event_id = invoked_ev.get("event_id")

        # 1. Load manifest & script
        try:
            manifest, _, script_path = self.store.load_manifest(skill_id, version)
        except (FileNotFoundError, ValueError) as exc:
            return self._make_failure_receipt(
                skill_id=skill_id,
                version=int(version) if version is not None else 0,
                workflow_name=skill_id,
                fallback_reason="load_failed",
                t_start=t_start,
                error_details={"message": f"{type(exc).__name__}: {exc}"},
            )

        baseline_tokens = sum(int(s.avg_tokens_used) for s in manifest.steps)

        # 2. Check enabled and rollback_disabled
        if not manifest.enabled:
            return self._make_failure_receipt(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="skill_disabled",
                t_start=t_start,
            )
        if manifest.rollback_disabled:
            return self._make_failure_receipt(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="rollback_disabled",
                t_start=t_start,
                error_details={"rollback_reason": manifest.rollback_reason},
            )

        # 3. Verify integrity (fail closed)
        ok, integrity_reason = manifest.verify_integrity(script_path)
        if not ok:
            return self._make_failure_receipt(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="integrity_failed",
                t_start=t_start,
                error_details={"reason": integrity_reason},
            )

        # 4. Validate typed inputs & regex patterns
        valid_inputs, effective_inputs, input_err = self._validate_inputs(manifest, inputs)
        if not valid_inputs:
            return self._make_failure_receipt(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="input_validation_failed",
                t_start=t_start,
                error_details={"reason": input_err},
            )

        # 5. Check preconditions
        pre_ctx: dict[str, Any] = {"inputs": effective_inputs, "outputs": {}}
        for cond in manifest.preconditions:
            cond_ok, cond_reason = _evaluate_condition(cond, pre_ctx)
            if not cond_ok:
                return self._make_failure_receipt(
                    skill_id=manifest.skill_id,
                    version=manifest.version,
                    workflow_name=manifest.workflow_name,
                    fallback_reason="precondition_failed",
                    t_start=t_start,
                    error_details={"reason": cond_reason, "field_path": cond.field_path},
                )

        if dry_run:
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
                    return self._make_failure_receipt(
                        skill_id=manifest.skill_id,
                        version=manifest.version,
                        workflow_name=manifest.workflow_name,
                        fallback_reason="template_render_failed",
                        t_start=t_start,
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
                baseline_tokens_saved=baseline_tokens,
            )
            return self._record_receipt(dry_receipt)

        # 6. Execute steps in order
        step_outputs: list[dict[str, Any]] = []
        aggregate_outputs: dict[str, Any] = {}
        total_tokens = 0

        for step in manifest.steps:
            context: dict[str, Any] = {
                "inputs": effective_inputs,
                "outputs": aggregate_outputs,
                "steps": step_outputs,
            }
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
                return self._make_failure_receipt(
                    skill_id=manifest.skill_id,
                    version=manifest.version,
                    workflow_name=manifest.workflow_name,
                    fallback_reason="template_render_failed",
                    t_start=t_start,
                    failed_step_index=step.step_index,
                    error_details={"message": f"{type(exc).__name__}: {exc}"},
                    step_outputs=step_outputs,
                    outputs=aggregate_outputs,
                    tokens_used=total_tokens,
                )

            rendered_step = copy.deepcopy(step)
            rendered_step.params = resolved_params
            result = self.execute_step(rendered_step, resolved_params, context)
            step_outputs.append(result)
            total_tokens += int(result.get("tokens_used", 0))
            if isinstance(result.get("outputs"), dict):
                aggregate_outputs.update(result["outputs"])

            if not result.get("succeeded") and not step.optional:
                if auto_heal and self.healer is not None:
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
                    )
                    heal_result = self.healer.heal_and_resume(
                        self, manifest, failure_ctx, effective_inputs
                    )
                    total_tokens += int(getattr(heal_result, "tokens_used", 0) or 0)
                    if getattr(heal_result, "healed", False):
                        heal_step_outputs = list(getattr(heal_result, "step_outputs", []) or [])
                        combined_outputs = heal_step_outputs if heal_step_outputs else list(step_outputs)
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
                            baseline_tokens_saved=max(0, baseline_tokens - total_tokens),
                        )
                        return self._record_receipt(healed_receipt)
                    heal_reason = (
                        getattr(heal_result, "error_message", "")
                        or getattr(heal_result, "repair_reason", "")
                        or "heal_failed"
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
                        },
                        step_outputs=step_outputs,
                        outputs=aggregate_outputs,
                        tokens_used=total_tokens,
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
                    },
                    step_outputs=step_outputs,
                    outputs=aggregate_outputs,
                    tokens_used=total_tokens,
                )

        executed_event_id: str | None = None
        if not dry_run:
            exec_kwargs: dict[str, Any] = {
                "capability_id": manifest.skill_id,
                "state": "executed",
                "kind": "smartscript",
                "detail": {"version": manifest.version},
                "execution_id": exec_id,
                "parent_event_id": invoked_event_id,
            }
            if provenance is not None:
                exec_kwargs["provenance"] = provenance
            exec_ev = emit_capability_ledger_event(target_ledger, **exec_kwargs)
            executed_event_id = exec_ev.get("event_id")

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
            if auto_heal and self.healer is not None and manifest.steps:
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
                )
                heal_result = self.healer.heal_and_resume(
                    self, manifest, failure_ctx, effective_inputs
                )
                total_tokens += int(getattr(heal_result, "tokens_used", 0) or 0)
                if getattr(heal_result, "healed", False):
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
                        step_outputs=list(getattr(heal_result, "step_outputs", step_outputs)),
                        outputs=copy.deepcopy(getattr(heal_result, "outputs", aggregate_outputs)),
                        latency_ms=(time.perf_counter() - t_start) * 1000.0,
                        tokens_used=total_tokens,
                        baseline_tokens_saved=max(0, baseline_tokens - total_tokens),
                    )
                    return self._record_receipt(healed_receipt)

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
            )

        # 8. Success receipt
        receipt = SmartScriptExecutionReceipt(
            receipt_id=uuid.uuid4().hex,
            timestamp_utc=_utc_now_iso(),
            skill_id=manifest.skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            execution_mode="system1",
            hit_or_miss="hit",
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
            baseline_tokens_saved=max(0, baseline_tokens - total_tokens),
        )
        return self._record_receipt(
            receipt,
            execution_id=exec_id,
            parent_event_id=executed_event_id,
            provenance=provenance,
            ledger_path=target_ledger,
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
    ) -> dict[str, Any]:
        """Run ``skill_id`` deterministically, verify outputs, and record ledger events."""
        target_ledger = Path(ledger_path) if ledger_path is not None else self.ledger_path
        exec_id = uuid.uuid4().hex
        self._last_effective_event_id = None
        receipt = self.run(
            skill_id,
            inputs or {},
            auto_heal=False,
            dry_run=False,
            execution_id=exec_id,
            provenance="synthetic_test",
            ledger_path=target_ledger,
        )
        succeeded = bool(receipt.success)
        if expected_outputs is None:
            outputs_match = True
        else:
            outputs_match = all(
                k in receipt.outputs and receipt.outputs[k] == v
                for k, v in expected_outputs.items()
            )
        verified = succeeded and outputs_match
        if verified:
            emit_capability_ledger_event(
                target_ledger,
                capability_id=skill_id,
                state="verified",
                kind="smartscript",
                execution_id=exec_id,
                parent_event_id=getattr(self, "_last_effective_event_id", None),
                provenance="synthetic_test",
                detail={
                    "mode": "deterministic_replay",
                    "receipt_id": receipt.receipt_id,
                },
            )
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
