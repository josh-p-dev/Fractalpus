"""Thin fail-closed Python bridge and reference DAG executor for SmartScript v2.

Dispatches canonical ``smartscript.v2`` DAG execution requests to the native
Blood runtime binary over stdin/stdout JSON, validates the response strictly,
and honestly falls back to the deterministic pure-Python reference executor
when the native binary is unavailable, disabled, times out, fails, or returns
malformed/invalid output.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.native_portal_bridge import check_bucket_a_step
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "smartscript.v2"
NATIVE_BACKEND = "native_blood_s0"
FALLBACK_BACKEND = "python_fallback"
_SHA256_CHUNK_SIZE = 65536
_VAR_PATTERN = re.compile(r"\$\{([^{}]+)\}|\{\{([^{}]+)\}\}")

_REQUIRED_RESPONSE_KEYS: tuple[str, ...] = (
    "schema_version",
    "ok",
    "backend",
    "workflow_id",
    "dry_run",
    "error",
    "error_code",
    "execution_order",
    "coerced_inputs",
    "steps",
    "elapsed_us",
    "native_elapsed_ms",
)


def _is_existing_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _file_sha256(path: Path | None) -> str | None:
    if path is None:
        return None
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while chunk := fh.read(_SHA256_CHUNK_SIZE):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"disallowed JSON constant: {value}")


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_non_negative_finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    num = float(value)
    return math.isfinite(num) and num >= 0.0


def resolve_smartscripts_runtime_binary(
    native_bin: str | Path | None = None,
) -> Path | None:
    """Resolve the native Blood ``smartscripts_runtime`` binary path.

    Resolution order (fail-closed when an explicit path is supplied):
    1. Explicit ``native_bin`` if provided and ``is_file()``.
    2. ``FRACTALPUS_SMARTSCRIPTS_RUNTIME_BIN`` env var if set and ``is_file()``.
    3. ``<repo_root>/native/smartscripts_runtime/target/release/smartscripts_runtime.exe``
       or ``smartscripts_runtime``.
    """
    if native_bin is not None:
        candidate = Path(native_bin).expanduser()
        return candidate if _is_existing_file(candidate) else None

    env_val = os.environ.get("FRACTALPUS_SMARTSCRIPTS_RUNTIME_BIN", "").strip()
    if env_val:
        candidate = Path(env_val).expanduser()
        if _is_existing_file(candidate):
            return candidate

    repo_root = Path(__file__).resolve().parents[2]
    runtime_dir = repo_root / "native" / "smartscripts_runtime"
    for base_dir in (runtime_dir / "target" / "release", runtime_dir):
        for name in ("smartscripts_runtime.exe", "smartscripts_runtime"):
            candidate = base_dir / name
            if _is_existing_file(candidate):
                return candidate
    return None


def _build_canonical_request(
    workflow: Mapping[str, Any],
    inputs: Mapping[str, Any] | None,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": str(workflow.get("workflow_id") or workflow.get("id") or "unnamed"),
        "dry_run": bool(dry_run),
        "input_schema": list(workflow.get("input_schema") or []),
        "inputs": dict(inputs or {}),
        "steps": [dict(step) for step in (workflow.get("steps") or [])],
    }


def _validate_response_payload(data: Any) -> str | None:
    if not isinstance(data, dict):
        return "root_not_object"
    for key in _REQUIRED_RESPONSE_KEYS:
        if key not in data:
            return f"missing_field:{key}"
    if data.get("schema_version") != SCHEMA_VERSION:
        return "schema_version_mismatch"
    if not isinstance(data.get("ok"), bool):
        return "ok_not_bool"
    if data.get("backend") != NATIVE_BACKEND:
        return "backend_mismatch"
    if not isinstance(data.get("workflow_id"), str):
        return "workflow_id_not_str"
    if not isinstance(data.get("dry_run"), bool):
        return "dry_run_not_bool"
    if data.get("error") is not None and not isinstance(data.get("error"), str):
        return "error_invalid"
    if data.get("error_code") is not None and not isinstance(data.get("error_code"), str):
        return "error_code_invalid"
    execution_order = data.get("execution_order")
    if not isinstance(execution_order, list) or not all(
        isinstance(item, str) for item in execution_order
    ):
        return "execution_order_invalid"
    if not isinstance(data.get("coerced_inputs"), dict):
        return "coerced_inputs_not_object"
    steps = data.get("steps")
    if not isinstance(steps, list) or not all(isinstance(item, dict) for item in steps):
        return "steps_invalid"
    if not _is_strict_int(data.get("elapsed_us")) or data["elapsed_us"] < 0:
        return "elapsed_us_invalid"
    if not _is_non_negative_finite_number(data.get("native_elapsed_ms")):
        return "native_elapsed_ms_invalid"
    return None


def _coerce_one_input(
    name: str,
    ptype: str,
    raw: Any,
    allowed: Sequence[str],
) -> Any:
    t = ptype.strip().lower()
    if t in {"str", "string"}:
        val: Any = str(raw)
        if "\x00" in val:
            raise ValueError(f"param '{name}' contains embedded NUL byte")
    elif t in {"int", "i64", "integer"}:
        if isinstance(raw, bool) or not str(raw).strip():
            raise ValueError(f"param '{name}' expected int, got {raw!r}")
        val = int(str(raw).strip(), 10)
    elif t in {"float", "f64", "number"}:
        if isinstance(raw, bool) or not str(raw).strip():
            raise ValueError(f"param '{name}' expected finite float, got {raw!r}")
        parsed = float(str(raw).strip())
        if not math.isfinite(parsed):
            raise ValueError(f"param '{name}' expected finite float, got {raw!r}")
        val = parsed
    elif t in {"bool", "boolean"}:
        if isinstance(raw, bool):
            val = raw
        else:
            low = str(raw).strip().lower()
            if low in {"true", "1", "yes"}:
                val = True
            elif low in {"false", "0", "no"}:
                val = False
            else:
                raise ValueError(f"param '{name}' expected bool, got {raw!r}")
    elif t in {"path", "filepath", "file_path"}:
        val = str(raw).strip()
        check_bucket_a_step(path=val)
    elif t in {"json", "json_object", "object"}:
        s = json.dumps(raw) if isinstance(raw, (dict, list)) else str(raw).strip()
        if not s:
            raise ValueError(f"param '{name}' expected json, got empty")
        val = json.dumps(
            json.loads(s, parse_constant=_reject_json_constant),
            separators=(",", ":"),
        )
    elif t in {"list", "array"}:
        if isinstance(raw, (list, tuple)):
            items: Any = list(raw)
        else:
            text = str(raw).strip()
            items = (
                json.loads(text, parse_constant=_reject_json_constant)
                if text.startswith("[")
                else [x.strip() for x in text.split(",") if x.strip()]
            )
        if not isinstance(items, list):
            raise ValueError(f"param '{name}' expected list")
        val = json.dumps([str(x) for x in items], separators=(",", ":"))
    else:
        raise ValueError(f"param '{name}' unsupported type '{ptype}'")

    if allowed and str(raw) not in allowed and str(val) not in allowed:
        raise ValueError(f"param '{name}' value {raw!r} not in allowed_values")
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def _validate_and_coerce_inputs(
    raw_inputs: Mapping[str, Any] | None,
    input_schema: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    raw = dict(raw_inputs or {})
    if not input_schema:
        return {
            k: ("true" if v else "false") if isinstance(v, bool) else str(v)
            for k, v in raw.items()
        }

    by_name: dict[str, Mapping[str, Any]] = {}
    for spec in input_schema:
        name = str(spec.get("name") or "").strip()
        if not name:
            raise ValueError("input_schema entry missing name")
        by_name[name] = spec

    for key in raw:
        if key not in by_name:
            raise ValueError(f"unknown parameter '{key}'")

    coerced: dict[str, Any] = {}
    for name, spec in by_name.items():
        ptype = str(spec.get("param_type", spec.get("type", "str")))
        allowed = [str(x) for x in (spec.get("allowed_values") or [])]
        if name in raw:
            coerced[name] = _coerce_one_input(name, ptype, raw[name], allowed)
        elif spec.get("default") is not None and not (
            spec.get("required", False) and spec.get("default") == ""
        ):
            coerced[name] = _coerce_one_input(name, ptype, spec["default"], allowed)
        elif spec.get("required", False):
            raise ValueError(f"missing required parameter '{name}'")
    return coerced


def _topological_sort_steps(
    steps: Sequence[Mapping[str, Any]],
) -> tuple[list[str], dict[str, Mapping[str, Any]]]:
    """Kahn's topological sort preserving input step order among ready nodes."""
    by_id: dict[str, Mapping[str, Any]] = {}
    order_index: dict[str, int] = {}
    deps_map: dict[str, list[str]] = {}

    for idx, step in enumerate(steps):
        step_id = str(step.get("id") or step.get("step_id") or "").strip()
        if not step_id:
            raise ValueError("INVALID_STEP:step missing id")
        if step_id in by_id:
            raise ValueError(f"DUPLICATE_STEP_ID:duplicate step id '{step_id}'")
        by_id[step_id] = step
        order_index[step_id] = idx
        raw_deps = step.get("depends_on") or []
        deps_map[step_id] = [str(d).strip() for d in raw_deps if str(d).strip()]

    in_degree: dict[str, int] = {sid: 0 for sid in by_id}
    dependents: dict[str, list[str]] = {sid: [] for sid in by_id}

    for sid, deps in deps_map.items():
        seen: set[str] = set()
        for dep in deps:
            if dep not in by_id:
                raise ValueError(
                    f"MISSING_DEPENDENCY:step '{sid}' depends on unknown step '{dep}'"
                )
            if dep in seen:
                continue
            seen.add(dep)
            in_degree[sid] += 1
            dependents[dep].append(sid)

    ready = [sid for sid in by_id if in_degree[sid] == 0]
    ready.sort(key=lambda s: order_index[s])

    execution_order: list[str] = []
    while ready:
        current = ready.pop(0)
        execution_order.append(current)
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
        ready.sort(key=lambda s: order_index[s])

    if len(execution_order) != len(by_id):
        raise ValueError("CYCLE_DETECTED:cycle detected in DAG steps")

    return execution_order, by_id


def _bind_template(
    value: str,
    coerced_inputs: Mapping[str, Any],
    step_outputs: Mapping[str, str],
) -> str:
    def _replace(match: re.Match[str]) -> str:
        expr = (match.group(1) or match.group(2) or "").strip()
        if expr.startswith("steps.") and expr.endswith(".output"):
            sid = expr[len("steps.") : -len(".output")].strip()
            return str(step_outputs.get(sid, ""))
        if expr in coerced_inputs:
            return str(coerced_inputs[expr])
        return match.group(0)

    return _VAR_PATTERN.sub(_replace, value)


def _error_response(
    *,
    workflow_id: str,
    dry_run: bool,
    error_code: str,
    error: str,
    coerced_inputs: Mapping[str, Any] | None,
    execution_order: list[str],
    step_results: list[dict[str, Any]],
    t0_ns: int,
) -> dict[str, Any]:
    elapsed_ns = max(0, time.perf_counter_ns() - t0_ns)
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": False,
        "backend": FALLBACK_BACKEND,
        "workflow_id": workflow_id,
        "dry_run": bool(dry_run),
        "error": error,
        "error_code": error_code,
        "execution_order": execution_order,
        "coerced_inputs": dict(coerced_inputs or {}),
        "steps": step_results,
        "elapsed_us": elapsed_ns // 1000,
        "native_elapsed_ms": None,
    }


def _apply_pure_transform(
    step: Mapping[str, Any],
    coerced_inputs: Mapping[str, Any],
    step_outputs: Mapping[str, str],
) -> str:
    op = str(step.get("op") or step.get("transform") or "identity").strip().lower()
    if step.get("template") is not None:
        raw_value = str(step["template"])
    elif step.get("value") is not None:
        raw_value = str(step["value"])
    else:
        raw_value = str(step.get("input", ""))
    bound = _bind_template(raw_value, coerced_inputs, step_outputs)
    if op == "upper":
        return bound.upper()
    if op == "lower":
        return bound.lower()
    if op == "strip":
        return bound.strip()
    if op == "concat":
        items = step.get("values") or step.get("args") or []
        sep = str(step.get("sep") or "")
        bound_items = [_bind_template(str(x), coerced_inputs, step_outputs) for x in items]
        return sep.join(bound_items)
    if op == "format" and step.get("template") is not None:
        return _bind_template(str(step["template"]), coerced_inputs, step_outputs)
    return bound


def execute_smartscript_v2_python_reference(
    workflow: Mapping[str, Any],
    inputs: Mapping[str, Any] | None = None,
    *,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Execute a ``smartscript.v2`` DAG using the deterministic Python reference."""
    t0_ns = time.perf_counter_ns()
    req = _build_canonical_request(workflow, inputs, dry_run=dry_run)
    workflow_id = req["workflow_id"]
    execution_order: list[str] = []
    step_results: list[dict[str, Any]] = []

    try:
        coerced_inputs = _validate_and_coerce_inputs(req["inputs"], req["input_schema"])
    except ValueError as exc:
        msg = str(exc)
        code = "BUCKET_A_BLOCKED" if msg.startswith("bucket_a_blocked:") else "INVALID_INPUT"
        return _error_response(
            workflow_id=workflow_id,
            dry_run=dry_run,
            error_code=code,
            error=msg,
            coerced_inputs={},
            execution_order=[],
            step_results=[],
            t0_ns=t0_ns,
        )

    try:
        check_bucket_a_step(inputs=coerced_inputs)
    except ValueError as exc:
        return _error_response(
            workflow_id=workflow_id,
            dry_run=dry_run,
            error_code="BUCKET_A_BLOCKED",
            error=str(exc),
            coerced_inputs=coerced_inputs,
            execution_order=[],
            step_results=[],
            t0_ns=t0_ns,
        )

    try:
        execution_order, by_id = _topological_sort_steps(req["steps"])
    except ValueError as exc:
        raw_msg = str(exc)
        if ":" in raw_msg:
            code, msg = raw_msg.split(":", 1)
        else:
            code, msg = "INVALID_DAG", raw_msg
        return _error_response(
            workflow_id=workflow_id,
            dry_run=dry_run,
            error_code=code,
            error=msg,
            coerced_inputs=coerced_inputs,
            execution_order=[],
            step_results=[],
            t0_ns=t0_ns,
        )

    step_outputs: dict[str, str] = {}
    for sid in execution_order:
        step = by_id[sid]
        kind = str(step.get("kind") or step.get("step_kind") or "pure_transform").strip().lower()
        step_path = step.get("path")
        non_empty_path = (
            str(step_path) if step_path is not None and str(step_path).strip() != "" else None
        )

        if kind in {"pure_transform", "transform"}:
            output = _apply_pure_transform(step, coerced_inputs, step_outputs)
            try:
                check_bucket_a_step(
                    path=non_empty_path,
                    inputs={"output": output},
                )
            except ValueError as exc:
                return _error_response(
                    workflow_id=workflow_id,
                    dry_run=dry_run,
                    error_code="BUCKET_A_BLOCKED",
                    error=str(exc),
                    coerced_inputs=coerced_inputs,
                    execution_order=execution_order,
                    step_results=step_results,
                    t0_ns=t0_ns,
                )
            step_outputs[sid] = output
            step_results.append(
                {
                    "id": sid,
                    "kind": "pure_transform",
                    "ok": True,
                    "exit_code": 0,
                    "output": output,
                    "bound_argv": [],
                    "error": "",
                }
            )
            continue

        if kind in {"command", "native_command"}:
            raw_argv = step.get("argv") or step.get("command_argv") or []
            if not isinstance(raw_argv, Sequence) or isinstance(raw_argv, (str, bytes)):
                return _error_response(
                    workflow_id=workflow_id,
                    dry_run=dry_run,
                    error_code="INVALID_STEP",
                    error=f"step '{sid}' command argv must be a list",
                    coerced_inputs=coerced_inputs,
                    execution_order=execution_order,
                    step_results=step_results,
                    t0_ns=t0_ns,
                )
            argv = [
                _bind_template(str(arg), coerced_inputs, step_outputs)
                for arg in raw_argv
            ]
            try:
                check_bucket_a_step(
                    argv=argv,
                    path=non_empty_path,
                )
            except ValueError as exc:
                return _error_response(
                    workflow_id=workflow_id,
                    dry_run=dry_run,
                    error_code="BUCKET_A_BLOCKED",
                    error=str(exc),
                    coerced_inputs=coerced_inputs,
                    execution_order=execution_order,
                    step_results=step_results,
                    t0_ns=t0_ns,
                )

            if dry_run:
                output = " ".join(argv)
                step_outputs[sid] = output
                step_results.append(
                    {
                        "id": sid,
                        "kind": "command",
                        "ok": True,
                        "exit_code": 0,
                        "output": output,
                        "bound_argv": argv,
                        "error": "",
                    }
                )
            else:
                proc = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    shell=False,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                stdout = proc.stdout.strip()
                step_outputs[sid] = stdout
                ok = proc.returncode == 0
                step_results.append(
                    {
                        "id": sid,
                        "kind": "command",
                        "ok": ok,
                        "exit_code": proc.returncode,
                        "output": stdout,
                        "bound_argv": argv,
                        "error": proc.stderr.strip(),
                    }
                )
                if not ok:
                    return _error_response(
                        workflow_id=workflow_id,
                        dry_run=dry_run,
                        error_code="STEP_FAILED",
                        error=f"step '{sid}' exited with code {proc.returncode}",
                        coerced_inputs=coerced_inputs,
                        execution_order=execution_order,
                        step_results=step_results,
                        t0_ns=t0_ns,
                    )
            continue

        return _error_response(
            workflow_id=workflow_id,
            dry_run=dry_run,
            error_code="INVALID_STEP",
            error=f"step '{sid}' unsupported kind '{kind}'",
            coerced_inputs=coerced_inputs,
            execution_order=execution_order,
            step_results=step_results,
            t0_ns=t0_ns,
        )

    elapsed_ns = max(0, time.perf_counter_ns() - t0_ns)
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "backend": FALLBACK_BACKEND,
        "workflow_id": workflow_id,
        "dry_run": bool(dry_run),
        "error": "",
        "error_code": "",
        "execution_order": execution_order,
        "coerced_inputs": coerced_inputs,
        "steps": step_results,
        "elapsed_us": elapsed_ns // 1000,
        "native_elapsed_ms": None,
    }


def _invoke_native_runtime(
    binary_path: Path,
    request_payload: Mapping[str, Any],
    *,
    timeout_s: float,
) -> tuple[dict[str, Any] | None, str | None, float]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [str(binary_path)],
            input=json.dumps(dict(request_payload)),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, "timeout", (time.perf_counter() - t0) * 1000.0
    except OSError as exc:
        return None, f"os_error:{type(exc).__name__}", (time.perf_counter() - t0) * 1000.0

    wall_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode not in (0, 1):
        return None, f"nonzero_exit:{proc.returncode}", wall_ms

    try:
        parsed = json.loads(proc.stdout, parse_constant=_reject_json_constant)
    except (ValueError, TypeError):
        return None, "malformed_json", wall_ms

    schema_err = _validate_response_payload(parsed)
    if schema_err is not None:
        return None, f"schema_mismatch:{schema_err}", wall_ms

    if proc.returncode != 0 and parsed.get("ok") is True:
        return None, "schema_mismatch:nonzero_exit_claims_ok", wall_ms

    return parsed, None, wall_ms


def execute_smartscript_v2_dag(
    workflow: Mapping[str, Any],
    inputs: Mapping[str, Any] | None = None,
    *,
    dry_run: bool = True,
    prefer_native: bool = True,
    native_bin: str | Path | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Execute a ``smartscript.v2`` DAG via native Blood with fail-closed fallback."""
    resolved: Path | None = None
    binary_sha256: str | None = None
    fallback_reason: str | None = None
    native_wall_ms: float | None = None

    if not prefer_native:
        fallback_reason = "prefer_native_disabled"
    else:
        resolved = resolve_smartscripts_runtime_binary(native_bin=native_bin)
        if resolved is None:
            fallback_reason = "native_binary_unavailable"
        else:
            binary_sha256 = _file_sha256(resolved)
            request_payload = _build_canonical_request(workflow, inputs, dry_run=dry_run)
            payload, err, native_wall_ms = _invoke_native_runtime(
                resolved,
                request_payload,
                timeout_s=timeout_s,
            )
            if err is not None:
                fallback_reason = err
            else:
                assert payload is not None
                result = dict(payload)
                result["used_native"] = True
                result["backend"] = NATIVE_BACKEND
                result["fallback_reason"] = None
                result["native_elapsed_ms"] = float(payload["native_elapsed_ms"])
                result["wall_ms"] = native_wall_ms
                result["binary_sha256"] = binary_sha256
                return result

    t_fb = time.perf_counter()
    fallback_result = execute_smartscript_v2_python_reference(
        workflow,
        inputs,
        dry_run=dry_run,
    )
    fb_ms = (time.perf_counter() - t_fb) * 1000.0
    total_wall_ms = fb_ms if native_wall_ms is None else (native_wall_ms + fb_ms)
    fallback_result["used_native"] = False
    fallback_result["backend"] = FALLBACK_BACKEND
    fallback_result["fallback_reason"] = fallback_reason
    fallback_result["native_elapsed_ms"] = None
    fallback_result["wall_ms"] = total_wall_ms
    fallback_result["binary_sha256"] = binary_sha256
    return fallback_result


def verify_dag_differential_parity(
    workflow: Mapping[str, Any],
    inputs: Mapping[str, Any] | None = None,
    *,
    dry_run: bool = True,
    native_bin: str | Path | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Run native and Python reference DAG executors and compare semantic parity."""
    native_result = execute_smartscript_v2_dag(
        workflow,
        inputs,
        dry_run=dry_run,
        prefer_native=True,
        native_bin=native_bin,
        timeout_s=timeout_s,
    )
    python_result = execute_smartscript_v2_python_reference(
        workflow,
        inputs,
        dry_run=dry_run,
    )

    mismatches: list[str] = []
    for field in (
        "schema_version",
        "ok",
        "workflow_id",
        "dry_run",
        "error_code",
        "execution_order",
        "coerced_inputs",
        "steps",
    ):
        if native_result.get(field) != python_result.get(field):
            mismatches.append(field)

    return {
        "schema_version": SCHEMA_VERSION,
        "parity_ok": not mismatches,
        "used_native": bool(native_result.get("used_native") is True),
        "fallback_reason": native_result.get("fallback_reason"),
        "mismatches": mismatches,
        "native": native_result,
        "python": python_result,
    }


__all__ = [
    "FALLBACK_BACKEND",
    "NATIVE_BACKEND",
    "SCHEMA_VERSION",
    "execute_smartscript_v2_dag",
    "execute_smartscript_v2_python_reference",
    "resolve_smartscripts_runtime_binary",
    "verify_dag_differential_parity",
]
