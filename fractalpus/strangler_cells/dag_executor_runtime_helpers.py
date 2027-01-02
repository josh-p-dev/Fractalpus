"""Cohesive runtime & verification helper cells extracted from ``dag_executor.py``.

GQ-3 #9165 (Epic #9159) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.smartscripts.dag_executor`` at module load time.
- Uses ``datetime.timezone.utc`` for Python 3.10+ compatibility.
- Zero ``INVENTED_CAP`` constants.
"""

from __future__ import annotations

import inspect
import json
import math
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import (
    InputParamSpec,
    SkillCondition,
    _matches_param_type,
    _strict_equal,
)
from fractalpus.smartscripts._primitives import (
    _evaluate_condition as _evaluate_skill_condition,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "ensure_default_smartscript_packs_seeded",
    "execute_step",
    "execute_step_once",
    "get_skill_status",
    "get_stats",
    "render_step_params",
    "retire_skill",
    "run_canary_recovery",
    "shadow_verify_skill",
    "update_capability_index",
    "utc_now_iso",
    "validate_inputs",
    "validate_typed_specs",
    "verify_deterministic_replay",
]


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def validate_typed_specs(
    specs: Sequence[InputParamSpec], values: Mapping[str, Any], *, apply_defaults: bool,
    keep_extra: bool, strict_allowed: bool, validate_defaults: bool = True, on_error: Callable[..., Any],
) -> tuple[bool, dict[str, Any], str]:
    validated: dict[str, Any] = {}
    spec_names = {s.name for s in specs}
    for spec in specs:
        from_default = False
        if spec.name in values:
            val = deepcopy(values[spec.name])
        elif apply_defaults:
            if spec.required and spec.default is None:
                return False, {}, on_error(spec.name, "required field is missing")
            if spec.default is None:
                continue
            val, from_default = deepcopy(spec.default), True
        elif spec.required:
            return False, {}, on_error(spec.name, "required field is missing")
        else:
            continue
        if from_default and not validate_defaults:
            validated[spec.name] = val
            continue
        if not _matches_param_type(val, spec.param_type):
            return False, {}, on_error(spec.name, f"expected type '{spec.param_type}', got '{type(val).__name__}'", kind="type", spec=spec, val=val)
        if spec.allowed_values is not None:
            matched = any(_strict_equal(val, a) for a in spec.allowed_values) if strict_allowed else (val in spec.allowed_values)
            if not matched:
                return False, {}, on_error(spec.name, f"value {val!r} not in allowed values {spec.allowed_values!r}", kind="allowed", spec=spec, val=val)
        validated[spec.name] = val
    if keep_extra:
        for k, v in values.items():
            if k not in spec_names:
                validated[k] = deepcopy(v)
    return True, validated, ""


def _resolve_recursive_renderer() -> Any:
    frame = inspect.currentframe()
    caller = None
    try:
        caller = frame.f_back.f_back if frame is not None and frame.f_back is not None else None
        if caller is not None and caller.f_code.co_name == "render_step_params" and caller.f_globals.get("__name__") == "fractalpus.smartscripts.runtime":
            bound = getattr(caller.f_locals.get("self"), "render_step_params", None)
            if callable(bound):
                return bound
    finally:
        del caller, frame
    return render_step_params


def render_step_params(params: Any, inputs: dict[str, Any], step_outputs: list[dict[str, Any]], *, defer_unresolved_steps: bool = False) -> Any:
    from fractalpus.smartscripts.runtime_cells.store import (
        _FULL_PLACEHOLDER_RE,
        _PLACEHOLDER_RE,
        _resolve_placeholder,
    )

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
                return str(_resolve_placeholder(expr, inputs, step_outputs))
            except (KeyError, IndexError):
                if defer_unresolved_steps and expr.strip().startswith("steps."):
                    return match.group(0)
                raise

        return _PLACEHOLDER_RE.sub(_replace, params)
    if isinstance(params, (list, tuple, dict)):
        renderer = _resolve_recursive_renderer()
        if isinstance(params, dict):
            return {k: renderer(v, inputs, step_outputs, defer_unresolved_steps=defer_unresolved_steps) for k, v in params.items()}
        rendered = [renderer(item, inputs, step_outputs, defer_unresolved_steps=defer_unresolved_steps) for item in params]
        return tuple(rendered) if isinstance(params, tuple) else rendered
    return deepcopy(params)


def execute_step(runtime: Any, step: Any, resolved_params: dict[str, Any], context: dict[str, Any], *, health_target: tuple[Path, int | None] | None = None) -> dict[str, Any]:
    from fractalpus.smartscripts.compiler import validate_step_safety
    from fractalpus.smartscripts.runtime_cells.failure_classifier import (
        _RUNNABLE_HEALTH_STATES,
        _dispatch_state,
        _is_trivial_noop_step,
    )

    ok, reason = validate_step_safety(step)
    if ok and step.step_kind == "shell":
        argv = resolved_params.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            ok, reason = False, "shell step requires non-empty list of string argv"
        else:
            jit_root = context.get("jit_root")
            if jit_root is not None:
                from fractalpus.smartscripts.native_portal_bridge import (
                    check_bucket_a_step,
                )

                try:
                    check_bucket_a_step(argv=argv)
                except ValueError as exc:
                    ok, reason = False, str(exc)
            if ok and any("<USER_HOME>" in tok for tok in argv):
                ok, reason = False, "user_home_placeholder_unsupported"
            if ok and jit_root is not None:
                resolved_params = {**resolved_params, "cwd": str(jit_root)}
    if not ok:
        return {"step_index": step.step_index, "step_kind": step.step_kind, "action": step.action, "exit_code": 1, "stdout": "", "stderr": reason, "outputs": {}, "latency_ms": 0.0, "tokens_used": 0, "succeeded": False, "attempts": 0, "error_message": f"unsafe step: {reason}"}

    max_retries = max(0, int(step.retry_max))
    raw_backoff = float(step.retry_backoff_s)
    backoff_s = max(0.0, raw_backoff) if math.isfinite(raw_backoff) else 0.0
    t_start, last_result, attempts = time.perf_counter(), {}, 0
    for attempt_idx in range(max_retries + 1):
        if health_target is not None:
            state, _ = _dispatch_state(*health_target)
            if state not in _RUNNABLE_HEALTH_STATES:
                return {"step_index": step.step_index, "succeeded": False, "attempts": attempts, "health_veto": f"health_{state}", "exit_code": 1}
        attempts = attempt_idx + 1
        last_result = runtime._execute_step_once(step, resolved_params, context)
        if last_result.get("succeeded"):
            break
        if attempt_idx < max_retries and backoff_s > 0.0:
            time.sleep(backoff_s)
    last_result["latency_ms"], last_result["attempts"] = (time.perf_counter() - t_start) * 1000.0, attempts
    if last_result.get("succeeded") and not last_result.get("skipped") and not _is_trivial_noop_step(step, resolved_params):
        last_result["baseline_tokens"] = max(0, int(step.avg_tokens_used))
    return last_result


_FAILURE_BOOL_KEYS: tuple[str, ...] = ("ok", "success", "succeeded", "passed")
_FAILED_VERDICT_VALUES: frozenset[str] = frozenset({"fail", "failed", "error"})


def _evaluate_structured_payload_semantics(
    ret: dict[str, Any],
    *,
    expected_exit_code: int = 0,
) -> tuple[bool, int, bool, str, bool | None, str]:
    """Return ``(succeeded, exit_code, operational_ok, product_verdict, outcome_verified, failure_reason)``."""
    failed_flag_key = next((k for k in _FAILURE_BOOL_KEYS if ret.get(k) is False), None)
    explicit_exit_present = "exit_code" in ret and ret["exit_code"] is not None and not isinstance(ret["exit_code"], bool)
    raw_verdict = ret.get("product_verdict")
    verdict_norm = str(raw_verdict).strip().lower() if raw_verdict is not None else ""
    verdict_failed = verdict_norm in _FAILED_VERDICT_VALUES

    exit_code = int(ret["exit_code"]) if explicit_exit_present else (1 if (failed_flag_key is not None or verdict_failed) else 0)
    operational_ok = ret["operational_ok"] if isinstance(ret.get("operational_ok"), bool) else True

    failure_reason = ""
    if failed_flag_key is not None:
        succeeded = False
        detail = str(ret.get("error_message") or ret.get("reason") or "").strip()
        failure_reason = detail or f"payload field {failed_flag_key!r} is False"
    elif verdict_failed:
        succeeded = False
        detail = str(ret.get("error_message") or ret.get("reason") or "").strip()
        failure_reason = detail or f"product_verdict={raw_verdict!r}"
    elif explicit_exit_present:
        succeeded = exit_code == int(expected_exit_code)
        if not succeeded:
            failure_reason = str(ret.get("error_message") or f"exit_code {exit_code} != expected {expected_exit_code}")
    else:
        succeeded = True

    if raw_verdict is not None:
        product_verdict = str(raw_verdict)
    elif failed_flag_key is not None or (explicit_exit_present and not succeeded):
        product_verdict = "failed"
    elif any(ret.get(k) is True for k in _FAILURE_BOOL_KEYS) or (explicit_exit_present and succeeded):
        product_verdict = "passed"
    else:
        product_verdict = "unknown"

    if isinstance(ret.get("outcome_verified"), bool):
        outcome_verified: bool | None = ret["outcome_verified"]
    elif not succeeded or verdict_failed:
        outcome_verified = False
    elif product_verdict == "passed" and succeeded:
        outcome_verified = True
    else:
        outcome_verified = None

    return succeeded, exit_code, operational_ok, product_verdict, outcome_verified, failure_reason


def execute_step_once(runtime: Any, step: Any, resolved_params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    kind = step.step_kind
    stdout = stderr = error_message = ""
    exit_code = tokens_used = 0
    succeeded = False
    operational_ok = False
    product_verdict = "unknown"
    outcome_verified: bool | None = None
    outputs: dict[str, Any] = {}

    if kind == "shell":
        env = {str(k): str(v) for k, v in resolved_params["env"].items()} if isinstance(resolved_params.get("env"), dict) else None
        try:
            proc = subprocess.run(resolved_params["argv"], check=False, shell=False, capture_output=True, text=True, timeout=step.timeout_s, cwd=resolved_params.get("cwd"), env=env, **windows_silent_subprocess_kwargs())
            context["shell_started"] = True
            stdout, stderr, exit_code = proc.stdout or "", proc.stderr or "", int(proc.returncode)
            operational_ok = True
            outputs, succeeded = {"stdout": stdout, "stderr": stderr, "exit_code": exit_code}, exit_code == int(step.expected_exit_code)
            product_verdict = "passed" if succeeded else "failed"
            outcome_verified = succeeded
            if not succeeded:
                error_message = f"exit_code {exit_code} != expected {step.expected_exit_code}"
        except subprocess.TimeoutExpired as exc:
            context["shell_started"] = True
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            exit_code, outputs, error_message = 124, {"stdout": stdout, "stderr": stderr, "exit_code": 124}, f"TimeoutExpired after {step.timeout_s}s"
            product_verdict, outcome_verified = "failed", False
        except OSError as exc:
            exit_code, stderr, error_message, outputs = 1, str(exc), f"OSError: {exc}", {"stdout": "", "stderr": str(exc), "exit_code": 1}
            product_verdict, outcome_verified = "failed", False
    elif kind == "python_callable":
        cname = step.action or str(resolved_params.get("callable_name", ""))
        fn = runtime.callable_registry.get(cname)
        if fn is None:
            exit_code, error_message = 1, f"callable {cname!r} not found in registry"
            stderr = error_message
            product_verdict, outcome_verified = "failed", False
        else:
            try:
                ret = fn(*resolved_params.get("args", ()), **resolved_params.get("kwargs", {})) if ("args" in resolved_params or "kwargs" in resolved_params) else fn(**{k: v for k, v in resolved_params.items() if k != "callable_name"})
                if isinstance(ret, dict):
                    outputs = deepcopy(ret)
                    succeeded, exit_code, operational_ok, product_verdict, outcome_verified, failure_reason = _evaluate_structured_payload_semantics(ret, expected_exit_code=int(step.expected_exit_code))
                    if not succeeded:
                        error_message = failure_reason or f"exit_code {exit_code} != expected {step.expected_exit_code}"
                        if not stderr:
                            stderr = error_message
                else:
                    outputs, succeeded, operational_ok, product_verdict = {"result": deepcopy(ret)}, True, True, "unknown"
            except Exception as exc:  # noqa: BLE001
                exit_code, stderr = 1, f"{type(exc).__name__}: {exc}"
                error_message = stderr
                product_verdict, outcome_verified = "failed", False
    elif kind == "gh_action":
        if runtime.gh_adapter is None:
            exit_code, error_message, stderr = 1, "no gh_adapter configured", "no gh_adapter configured"
            product_verdict, outcome_verified = "failed", False
        else:
            try:
                ret = runtime.gh_adapter(step, resolved_params)
                if isinstance(ret, dict):
                    outputs = deepcopy(ret.get("outputs", ret))
                    stdout, stderr, tokens_used = str(ret.get("stdout", "")), str(ret.get("stderr", "")), int(ret.get("tokens_used", 0))
                    succeeded, exit_code, operational_ok, product_verdict, outcome_verified, failure_reason = _evaluate_structured_payload_semantics(ret, expected_exit_code=int(step.expected_exit_code))
                    if not succeeded:
                        error_message = str(ret.get("error_message") or failure_reason or f"gh_action failed with exit_code {exit_code}")
                        if not stderr:
                            stderr = error_message
                else:
                    outputs, succeeded, operational_ok, product_verdict = {"result": deepcopy(ret)}, True, True, "unknown"
            except Exception as exc:  # noqa: BLE001
                exit_code, stderr = 1, f"{type(exc).__name__}: {exc}"
                error_message = stderr
                product_verdict, outcome_verified = "failed", False
    elif kind == "assertion":
        operational_ok = True
        if (raw_cond := resolved_params.get("condition")) is not None:
            cond = raw_cond if isinstance(raw_cond, SkillCondition) else SkillCondition.from_dict(raw_cond)
            ok_c, cond_reason = _evaluate_skill_condition(cond, context)
            succeeded, exit_code, outputs = ok_c, (0 if ok_c else 1), {"passed": ok_c, "reason": cond_reason}
            product_verdict, outcome_verified = ("passed" if ok_c else "failed"), ok_c
            if not ok_c:
                error_message = stderr = cond_reason
        else:
            passed = bool(resolved_params.get("passed", False))
            succeeded, exit_code, outputs = passed, (0 if passed else 1), {"passed": passed}
            product_verdict, outcome_verified = ("passed" if passed else "failed"), passed
            if not passed:
                error_message = stderr = str(resolved_params.get("message") or "assertion failed")
    else:
        exit_code, error_message = 1, f"unsupported step_kind {kind!r}"
        stderr = error_message
        product_verdict, outcome_verified = "failed", False

    return {"step_index": step.step_index, "step_kind": kind, "action": step.action, "exit_code": exit_code, "stdout": stdout, "stderr": stderr, "outputs": outputs, "latency_ms": 0.0, "tokens_used": tokens_used, "succeeded": succeeded, "operational_ok": operational_ok, "product_verdict": product_verdict, "outcome_verified": outcome_verified, "attempts": 1, "error_message": error_message}


def validate_inputs(manifest: Any, inputs: dict[str, Any]) -> tuple[bool, dict[str, Any], str]:
    def _fmt_err(name: str, _detail: str, *, kind: str = "missing", spec: Any = None, val: Any = None) -> str:
        if kind == "type" and spec is not None:
            return f"input {name!r} expected type {spec.param_type!r}, got {type(val).__name__}"
        if kind == "allowed" and spec is not None:
            return f"input {name!r}={val!r} not in allowed_values {spec.allowed_values!r}"
        return f"missing required input {name!r}"

    ok, effective, err = validate_typed_specs(manifest.input_schema, inputs, apply_defaults=True, keep_extra=True, strict_allowed=True, validate_defaults=False, on_error=_fmt_err)
    if not ok:
        return False, {}, err
    for key, pattern in manifest.input_patterns.items():
        if key not in effective:
            continue
        try:
            if re.fullmatch(pattern, str(effective[key])) is None:
                return False, {}, f"input {key!r}={effective[key]!r} did not match pattern {pattern!r}"
        except re.error as exc:
            return False, {}, f"invalid input_patterns regex for {key!r}: {exc}"
    return True, effective, ""


def run_canary_recovery(runtime: Any, *, repo_root: Path | str | None = None, heal: bool = True, skill_ids: Sequence[str] | None = None) -> dict[str, Any]:
    from fractalpus.smartscripts.canary import run_smartscript_canary
    from fractalpus.smartscripts.runtime_cells.store import _resolve_repo_root

    return run_smartscript_canary(_resolve_repo_root(runtime.store.store_dir, repo_root), store_dir=runtime.store.store_dir, heal=heal, skill_ids=skill_ids)


def get_stats(receipt_log_path: Path) -> dict[str, Any]:
    zeros: dict[str, Any] = {"total_runs": 0, "successful_runs": 0, "system1_hits": 0, "system1_hit_rate": 0.0, "heals_performed": 0, "fallbacks": 0, "avg_latency_ms": 0.0, "tokens_used": 0, "baseline_tokens_saved": 0}
    if not receipt_log_path.is_file():
        return zeros
    total_runs = successful_runs = system1_hits = heals_performed = fallbacks = tokens_used = baseline_tokens_saved = corrupt_lines = 0
    total_latency_ms = 0.0
    with receipt_log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not (s := line.strip().strip("\x00")):
                continue
            try:
                data = json.loads(s)
            except (json.JSONDecodeError, ValueError):
                corrupt_lines += 1
                continue
            if not isinstance(data, dict):
                corrupt_lines += 1
                continue
            if data.get("execution_mode") == "dry_run" or data.get("hit_or_miss") == "dry_run":
                continue
            total_runs += 1
            successful_runs += int(bool(data.get("success")))
            system1_hits += int(data.get("hit_or_miss") == "hit")
            heals_performed += int(bool(data.get("healed")))
            fallbacks += int(bool(data.get("fallback_to_system2")))
            total_latency_ms += float(data.get("latency_ms", 0.0))
            tokens_used += int(data.get("tokens_used", 0))
            baseline_tokens_saved += int(data.get("baseline_tokens_saved", 0))
    if not total_runs:
        result = dict(zeros)
    else:
        result = {"total_runs": total_runs, "successful_runs": successful_runs, "system1_hits": system1_hits, "system1_hit_rate": system1_hits / total_runs, "heals_performed": heals_performed, "fallbacks": fallbacks, "avg_latency_ms": total_latency_ms / total_runs, "tokens_used": tokens_used, "baseline_tokens_saved": baseline_tokens_saved}
    if corrupt_lines:
        result["corrupt_lines"] = corrupt_lines
        result["warning"] = f"skipped {corrupt_lines} corrupt line(s) in {receipt_log_path.name}"
    return result


def update_capability_index(store_dir: Path | str, *, fractalpus_version: str | None = None) -> dict[str, Any]:
    from fractalpus.smartscripts.compiler import refresh_capability_index

    if fractalpus_version is None:
        return json.loads(refresh_capability_index(store_dir).read_text(encoding="utf-8"))
    return json.loads(refresh_capability_index(store_dir, fractalpus_version=fractalpus_version).read_text(encoding="utf-8"))


def shadow_verify_skill(
    skill_id: str, *, store_dir: Path | str = ".ops/smartscripts", version: int | None = None,
    fixtures: list[dict[str, Any]] | None = None, auto_activate: bool = False,
    allow_synthetic: bool = False, check_shadowing: bool = True,
) -> dict[str, Any]:
    from fractalpus.smartscripts.recorder import PROVENANCE_SYNTHETIC
    from fractalpus.smartscripts.runtime_cells.failure_classifier import (
        _is_trivial_noop_step,
    )
    from fractalpus.smartscripts.runtime_cells.store import (
        SmartScriptStore,
        _atomic_write_json,
        _discover_versions,
    )

    root = Path(store_dir)
    store = SmartScriptStore(root, include_builtin=False)
    try:
        manifest, _, script_path = store.load_manifest(skill_id, version)
    except (FileNotFoundError, ValueError) as exc:
        return {"skill_id": skill_id, "verified": False, "reason": f"load_failed: {exc}"}
    ok, integrity_reason = manifest.verify_integrity(script_path)
    if not ok:
        return {"skill_id": skill_id, "verified": False, "reason": f"integrity_failed: {integrity_reason}"}
    if not allow_synthetic and manifest.provenance == PROVENANCE_SYNTHETIC:
        return {"skill_id": skill_id, "verified": False, "reason": "synthetic_provenance_rejected", "policy": "NC-RSI-2"}
    if len(manifest.steps) < 2:
        return {"skill_id": skill_id, "verified": False, "reason": "insufficient_steps", "policy": "AG-RSI-1", "step_count": len(manifest.steps)}
    if any(_is_trivial_noop_step(s, s.params if isinstance(s.params, dict) else {}) for s in manifest.steps):
        return {"skill_id": skill_id, "verified": False, "reason": "trivial_noop_step_rejected", "policy": "AG-RSI-1"}
    if not manifest.preconditions or not manifest.postconditions:
        return {"skill_id": skill_id, "verified": False, "reason": "missing_pre_or_postconditions", "policy": "AG-RSI-1"}
    if check_shadowing:
        try:
            from fractalpus.smartscripts.fleet_ops import FLEET_SKILL_IDS

            if skill_id in FLEET_SKILL_IDS:
                return {"skill_id": skill_id, "verified": False, "reason": "shadows_builtin_fleet_skill"}
        except ImportError:
            pass
    fixture_results: list[dict[str, Any]] = []
    if fixtures:
        from fractalpus.smartscripts.runtime import SmartScriptRuntime

        rt = SmartScriptRuntime(root)
        for idx, fx in enumerate(fixtures):
            fx_in = fx.get("inputs", {}) if isinstance(fx, dict) else {}
            fx_exp = fx.get("expected_outputs") if isinstance(fx, dict) else None
            rec = rt.run(skill_id, fx_in, version=manifest.version, auto_heal=False, dry_run=False, provenance=manifest.provenance)
            matched = bool(rec.success) and not bool(rec.healed) and rec.version == manifest.version and (fx_exp is None or all(k in rec.outputs and rec.outputs[k] == v for k, v in fx_exp.items()))
            fixture_results.append({"index": idx, "passed": matched, "receipt_id": rec.receipt_id})
            if not matched:
                return {"skill_id": skill_id, "version": manifest.version, "verified": False, "reason": f"fixture_{idx}_failed", "fixtures": fixture_results}
    if auto_activate:
        sdir = store.skill_dir(skill_id)
        active_path = sdir / "active.json"
        try:
            existing = json.loads(active_path.read_text(encoding="utf-8")) if active_path.is_file() else {}
        except (OSError, json.JSONDecodeError):
            existing = {}
        prev_v = existing.get("active_version")
        _atomic_write_json(active_path, {
            **existing, "skill_id": skill_id, "active_version": manifest.version,
            "previous_version": prev_v if prev_v != manifest.version else existing.get("previous_version"),
            "versions": sorted(set(_discover_versions(sdir)) | set(existing.get("versions", [])) | {manifest.version}),
            "health_state": "healthy", "consecutive_failures": 0,
        })
        update_capability_index(root)
    return {"skill_id": skill_id, "version": manifest.version, "verified": True, "reason": "ok", "auto_activated": auto_activate, "fixtures": fixture_results}


def retire_skill(skill_id: str, *, store_dir: Path | str = ".ops/smartscripts", reason: str = "") -> dict[str, Any]:
    from fractalpus.smartscripts.healer import _health_lock, _read_state_file
    from fractalpus.smartscripts.runtime_cells.store import (
        SmartScriptStore,
        _atomic_write_json,
    )

    root = Path(store_dir)
    sdir = SmartScriptStore(root, include_builtin=False).skill_dir(skill_id)
    if not sdir.is_dir():
        return {"skill_id": skill_id, "retired": False, "reason": "skill_not_found"}
    with _health_lock(sdir):
        from fractalpus.smartscripts.healer import sync_health_record_fields

        health = _read_state_file(sdir / "health.json")
        sync_health_record_fields(health, "retired", skill_id=skill_id)
        health.update({"retired_reason": reason, "retired_utc": utc_now_iso()})
        _atomic_write_json(sdir / "health.json", health)
        active_path = sdir / "active.json"
        if active_path.is_file():
            try:
                active_data = json.loads(active_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                active_data = {"skill_id": skill_id}
            sync_health_record_fields(active_data, "retired", skill_id=skill_id)
            _atomic_write_json(active_path, active_data)
        update_capability_index(root)
    return {"skill_id": skill_id, "retired": True, "reason": reason}


def get_skill_status(skill_id: str | None = None, *, store_dir: Path | str = ".ops/smartscripts") -> dict[str, Any]:
    from fractalpus.smartscripts.healer import _health_lock, _health_snapshot
    from fractalpus.smartscripts.runtime_cells.store import (
        SmartScriptStore,
        _discover_versions,
    )

    root = Path(store_dir)
    store = SmartScriptStore(root, include_builtin=False)
    if skill_id is not None:
        sdir = store.skill_dir(skill_id)
        if not sdir.is_dir():
            return {"skill_id": skill_id, "exists": False}
        with _health_lock(sdir):
            state, health, active_data = _health_snapshot(sdir)
        return {"skill_id": skill_id, "exists": True, "active_version": active_data.get("active_version"), "previous_version": active_data.get("previous_version"), "versions": _discover_versions(sdir), "health_state": state, "consecutive_failures": int(health.get("consecutive_failures", 0)), "degraded": bool(health.get("degraded", False))}
    skills = [get_skill_status(str(s["skill_id"]), store_dir=root) for s in store.list_skills()]
    return {"store_dir": str(root), "count": len(skills), "skills": skills}


def verify_deterministic_replay(
    runtime: Any, skill_id: str, inputs: dict[str, Any] | None = None, *,
    expected_outputs: dict[str, Any] | None = None, ledger_path: Path | str | None = None,
    provenance: str | None = None, require_live_provenance: bool = True,
) -> dict[str, Any]:
    from fractalpus.smartscripts.recorder import emit_capability_ledger_event
    from fractalpus.smartscripts.runtime_cells.failure_classifier import _has_live_work

    target_ledger, exec_id = Path(ledger_path) if ledger_path is not None else runtime.ledger_path, uuid.uuid4().hex
    runtime._last_effective_event_id = None
    replay_inputs = dict(inputs or {})
    eff_dry = replay_inputs.get("dry_run") is True
    if not eff_dry and "dry_run" not in replay_inputs:
        try:
            loaded_manifest, _, _ = runtime.store.load_manifest(skill_id)
            eff_dry = any(getattr(s, "name", None) == "dry_run" and getattr(s, "default", None) is True for s in (loaded_manifest.input_schema or ()))
        except (FileNotFoundError, ValueError):
            pass
    if eff_dry:
        return {"skill_id": skill_id, "execution_id": exec_id, "verified": False, "succeeded": False, "outputs_match": False, "receipt_id": None, "outputs": {}, "ledger_path": str(target_ledger), "reason": "dry_run_not_allowed_for_replay_verification"}
    receipt = runtime.run(skill_id, replay_inputs, auto_heal=False, dry_run=False, execution_id=exec_id, provenance=provenance, ledger_path=target_ledger, require_live_provenance=require_live_provenance)
    succeeded = bool(receipt.success) and receipt.execution_mode != "dry_run" and _has_live_work(receipt.step_outputs)
    outputs_match = True if expected_outputs is None else all(k in receipt.outputs and receipt.outputs[k] == v for k, v in expected_outputs.items())
    eff_ev = getattr(runtime, "_last_effective_event_id", None)
    verified = succeeded and outputs_match and (eff_ev is not None)
    if verified:
        vk: dict[str, Any] = {"capability_id": skill_id, "state": "verified", "kind": "smartscript", "execution_id": exec_id, "parent_event_id": eff_ev, "detail": {"mode": "deterministic_replay", "receipt_id": receipt.receipt_id}}
        if (receipt.provenance or provenance) is not None:
            vk["provenance"] = receipt.provenance or provenance
        emit_capability_ledger_event(target_ledger, **vk)
    return {"skill_id": skill_id, "execution_id": exec_id, "verified": verified, "succeeded": succeeded, "outputs_match": outputs_match, "receipt_id": receipt.receipt_id, "outputs": deepcopy(receipt.outputs), "ledger_path": str(target_ledger)}


def ensure_default_smartscript_packs_seeded(repo_root: Path | str, *, store_dir: Path | str | None = None, overwrite: bool = False) -> dict[str, Any]:
    """Ensure default Fleet, stack, and real-computer SmartScript v2 packs are seeded."""
    from fractalpus.smartscripts.fleet_starter_pack import seed_default_smartscripts

    return seed_default_smartscripts(repo_root, store_dir=store_dir, overwrite=overwrite, include_real_computer_packs=True)
