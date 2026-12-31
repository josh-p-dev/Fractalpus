"""Cellular CLI command: ``fractalpus smartscript-native``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.cli_json_arg import load_json_arg, parse_ps51_json
from fractalpus.commands import CommandSpec
from fractalpus.smartscripts.blood_runner_bridge import (
    benchmark_native_vs_python,
    build_sample_dag,
    run_smartscript_dag,
    validate_smartscript_dag,
)


def _load_dag_or_sample(
    input_path: str | None,
    *,
    step_count: int = 4,
    json_file: str | None = None,
    json_b64: str | None = None,
) -> dict[str, Any]:
    if json_file or json_b64:
        return load_json_arg(json_file=json_file, json_b64=json_b64)
    if not input_path:
        return build_sample_dag(step_count=step_count)
    stripped = input_path.strip()
    if stripped.startswith("{"):
        loaded = parse_ps51_json(stripped)
        if not isinstance(loaded, dict):
            raise TypeError("Expected JSON object in '--input'.")
        return loaded
    raw = Path(input_path).read_text(encoding="utf-8")
    loaded = parse_ps51_json(raw)
    if not isinstance(loaded, dict):
        raise TypeError(f"Expected JSON object in '{input_path}'.")
    return loaded


def _print_result(result: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return
    status = "OK" if result.get("ok") else "FAIL"
    backend = result.get("backend", "unknown")
    workflow_id = result.get("workflow_id", "")
    print(f"[{status}] workflow={workflow_id} backend={backend}")
    if result.get("fallback_reason"):
        print(f"fallback_reason={result['fallback_reason']}")
    if result.get("error"):
        code = result.get("error_code", "")
        print(f"error={code}: {result['error']}" if code else f"error={result['error']}")
    if "speedup_ratio" in result:
        print(
            f"speedup={result['speedup_ratio']}x parity_ok={result['parity_ok']} "
            f"sub_ms_native={result['sub_millisecond_native']}"
        )


def cmd_smartscript_native(args: argparse.Namespace) -> int:
    """Execute ``fractalpus smartscript-native`` subcommands."""
    action = getattr(args, "native_action", None)
    as_json = bool(getattr(args, "json", False))
    force_python = bool(getattr(args, "force_python", False))
    input_path = getattr(args, "input", None)
    json_file = getattr(args, "json_file", None)
    json_b64 = getattr(args, "json_b64", None)

    try:
        if action == "validate":
            dag = _load_dag_or_sample(input_path, json_file=json_file, json_b64=json_b64)
            result = validate_smartscript_dag(dag, force_python=force_python)
        elif action == "run":
            dag = _load_dag_or_sample(input_path, json_file=json_file, json_b64=json_b64)
            result = run_smartscript_dag(
                dag,
                dry_run=bool(getattr(args, "dry_run", False)),
                force_python=force_python,
            )
        elif action == "bench":
            step_count = int(getattr(args, "steps", 4))
            dag = (
                _load_dag_or_sample(
                    input_path,
                    step_count=step_count,
                    json_file=json_file,
                    json_b64=json_b64,
                )
                if (input_path or json_file or json_b64)
                else None
            )
            result = benchmark_native_vs_python(
                dag,
                iterations=int(getattr(args, "iterations", 100)),
                step_count=step_count,
                force_python=force_python,
            )
        else:
            result = {
                "ok": False,
                "backend": "python_fallback",
                "error": f"Unknown smartscript-native action: {action}",
                "error_code": "UNKNOWN_ACTION",
            }
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        result = {
            "ok": False,
            "backend": "python_fallback",
            "error": str(exc),
            "error_code": "INPUT_ERROR",
        }

    _print_result(result, as_json=as_json)
    return 0 if bool(result.get("ok", False)) else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``smartscript-native`` subcommand."""
    p_native = subparsers.add_parser(
        "smartscript-native",
        help="Validate, run, or benchmark SmartScript DAGs via the native Blood runner.",
    )
    action_parsers = p_native.add_subparsers(dest="native_action", required=True)

    p_validate = action_parsers.add_parser(
        "validate",
        help="Validate a SmartScript DAG.",
    )
    p_validate.add_argument(
        "--input",
        default=None,
        help="Optional path to a SmartScript DAG JSON file or inline JSON object (uses built-in sample if omitted).",
    )
    p_validate.add_argument(
        "--json-file",
        dest="json_file",
        default=None,
        help="Optional path to a SmartScript DAG JSON file (or '-' for stdin).",
    )
    p_validate.add_argument(
        "--json-b64",
        dest="json_b64",
        default=None,
        help="Optional base64-encoded UTF-8 SmartScript DAG JSON object.",
    )
    p_validate.add_argument(
        "--force-python",
        action="store_true",
        default=False,
        help="Force deterministic pure-Python fallback backend.",
    )
    p_validate.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output machine-readable JSON.",
    )
    p_validate.set_defaults(func=cmd_smartscript_native)

    p_run = action_parsers.add_parser(
        "run",
        help="Execute a SmartScript DAG.",
    )
    p_run.add_argument(
        "--input",
        default=None,
        help="Optional path to a SmartScript DAG JSON file or inline JSON object (uses built-in sample if omitted).",
    )
    p_run.add_argument(
        "--json-file",
        dest="json_file",
        default=None,
        help="Optional path to a SmartScript DAG JSON file (or '-' for stdin).",
    )
    p_run.add_argument(
        "--json-b64",
        dest="json_b64",
        default=None,
        help="Optional base64-encoded UTF-8 SmartScript DAG JSON object.",
    )
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Validate and simulate execution without running step commands.",
    )
    p_run.add_argument(
        "--force-python",
        action="store_true",
        default=False,
        help="Force deterministic pure-Python fallback backend.",
    )
    p_run.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output machine-readable JSON.",
    )
    p_run.set_defaults(func=cmd_smartscript_native)

    p_bench = action_parsers.add_parser(
        "bench",
        help="Benchmark native Blood runner vs pure-Python fallback.",
    )
    p_bench.add_argument(
        "--input",
        default=None,
        help="Optional path to a SmartScript DAG JSON file or inline JSON object (uses built-in sample if omitted).",
    )
    p_bench.add_argument(
        "--json-file",
        dest="json_file",
        default=None,
        help="Optional path to a SmartScript DAG JSON file (or '-' for stdin).",
    )
    p_bench.add_argument(
        "--json-b64",
        dest="json_b64",
        default=None,
        help="Optional base64-encoded UTF-8 SmartScript DAG JSON object.",
    )
    p_bench.add_argument(
        "--iterations",
        type=int,
        default=100,
        help="Number of benchmark iterations (default: 100).",
    )
    p_bench.add_argument(
        "--steps",
        type=int,
        default=4,
        help="Number of steps for the built-in sample DAG (default: 4).",
    )
    p_bench.add_argument(
        "--force-python",
        action="store_true",
        default=False,
        help="Force deterministic pure-Python fallback backend.",
    )
    p_bench.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output machine-readable JSON.",
    )
    p_bench.set_defaults(func=cmd_smartscript_native)

    p_native.set_defaults(func=cmd_smartscript_native)
    return p_native


COMMAND_SPEC = CommandSpec(
    name="smartscript-native",
    help="Validate, run, or benchmark SmartScript DAGs via the native Blood runner.",
    register_parser=register_parser,
    handler=cmd_smartscript_native,
    group="smartscripts",
)
