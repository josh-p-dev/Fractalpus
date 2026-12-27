"""Step rendering, input validation, guarded single-step execution, and runtime stats."""

from __future__ import annotations

import copy
import inspect
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Sequence

from fractalpus.smartscripts._primitives import (
    SkillCondition,
    _evaluate_condition,
    _matches_param_type,
    _strict_equal,
)
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    validate_step_safety,
)
from fractalpus.smartscripts.runtime_cells.failure_classifier import (
    _RUNNABLE_HEALTH_STATES,
    _dispatch_state,
    _is_trivial_noop_step,
)
from fractalpus.smartscripts.runtime_cells.store import (
    _FULL_PLACEHOLDER_RE,
    _PLACEHOLDER_RE,
    _resolve_placeholder,
    _resolve_repo_root,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _resolve_recursive_renderer() -> Any:
    """Dispatch nested rendering through ``self.render_step_params`` when invoked from ``SmartScriptRuntime``."""
    frame = inspect.currentframe()
    caller = None
    try:
        caller = frame.f_back.f_back if frame is not None and frame.f_back is not None else None
        if (
            caller is not None
            and caller.f_code.co_name == "render_step_params"
            and caller.f_globals.get("__name__") == "fractalpus.smartscripts.runtime"
        ):
            caller_self = caller.f_locals.get("self")
            bound = getattr(caller_self, "render_step_params", None)
            if callable(bound):
                return bound
    finally:
        del caller
        del frame
    return render_step_params


def render_step_params(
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
        renderer = _resolve_recursive_renderer()
        return [
            renderer(
                item,
                inputs,
                step_outputs,
                defer_unresolved_steps=defer_unresolved_steps,
            )
            for item in params
        ]
    if isinstance(params, tuple):
        renderer = _resolve_recursive_renderer()
        return tuple(
            renderer(
                item,
                inputs,
                step_outputs,
                defer_unresolved_steps=defer_unresolved_steps,
            )
            for item in params
        )
    if isinstance(params, dict):
        renderer = _resolve_recursive_renderer()
        return {
            k: renderer(
                v,
                inputs,
                step_outputs,
                defer_unresolved_steps=defer_unresolved_steps,
            )
            for k, v in params.items()
        }
    return copy.deepcopy(params)


def execute_step(
    runtime: Any,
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
                from fractalpus.smartscripts.autonomic_jit_distiller import jit_argv_rejection_reason

                # Rendered values and filesystem links can change since compilation.
                rejection = jit_argv_rejection_reason(argv, jit_root)
                if rejection:
                    ok, reason = False, rejection
            if ok and any("<USER_HOME>" in tok for tok in argv):
                from fractalpus.smartscripts.autonomic_jit_distiller import resolve_user_home_in_argv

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
        last_result = runtime._execute_step_once(step, resolved_params, context)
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


def execute_step_once(
    runtime: Any,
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
        fn = runtime.callable_registry.get(callable_name)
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
        if runtime.cul_adapter is None:
            exit_code = 1
            error_message = "no cul_adapter configured"
            stderr = error_message
        else:
            try:
                ret = runtime.cul_adapter(step, resolved_params)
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


def validate_inputs(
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


def run_canary_recovery(
    runtime: Any,
    *,
    repo_root: Path | str | None = None,
    heal: bool = True,
    skill_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run deterministic SmartScriptCanary recovery against this runtime's store."""
    from fractalpus.smartscripts.canary import run_smartscript_canary

    root = _resolve_repo_root(runtime.store.store_dir, repo_root)
    return run_smartscript_canary(
        root,
        store_dir=runtime.store.store_dir,
        heal=heal,
        skill_ids=skill_ids,
    )


def get_stats(receipt_log_path: Path) -> dict[str, Any]:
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
    if not receipt_log_path.is_file():
        return zeros

    total_runs = 0
    successful_runs = 0
    system1_hits = 0
    heals_performed = 0
    fallbacks = 0
    total_latency_ms = 0.0
    tokens_used = 0
    baseline_tokens_saved = 0

    with receipt_log_path.open("r", encoding="utf-8") as fh:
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
