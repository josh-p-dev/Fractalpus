"""Self-registering cellular CLI command: ``fractalpus smartscript-compile``.

Subcommands (stdin/stdout pipeable):
- ``fractalpus smartscript-compile compile [input] [--input PATH] [--workflow-id ID] [--out PATH] [--ops-dir PATH] [--json]``
- ``fractalpus smartscript-compile validate [input] [--input PATH] [--ops-dir PATH] [--json]``
- ``fractalpus smartscript-compile explain [input] [--input PATH] [--out PATH] [--ops-dir PATH] [--json]``
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, is_dataclass
from enum import Enum
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
import uuid

from fractalpus.commands import CommandSpec

__all__ = ["COMMAND_SPEC", "cmd_smartscript_compile", "register_parser"]


class _InputError(ValueError):
    """Raised when CLI input path or JSON payload cannot be loaded."""


def _find_repo_root() -> Path:
    cwd = Path.cwd().resolve()
    for candidate in (cwd, *cwd.parents):
        if (candidate / ".git").exists() or (candidate / "fractalpus.config.json").exists():
            return candidate
    return cwd


def _validate_path_str(raw: str, *, label: str) -> Path:
    if not raw or not raw.strip():
        raise _InputError(f"{label} must be a non-empty path")
    if "\x00" in raw:
        raise _InputError(f"{label} contains a NUL byte")
    try:
        return Path(raw).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise _InputError(f"cannot resolve {label}: {exc}") from exc


def _resolve_source(args: argparse.Namespace) -> str:
    positional = getattr(args, "input", None)
    flagged = getattr(args, "input_flag", None)
    if positional is not None and flagged is not None:
        raise _InputError("provide either positional input or --input, not both")
    if positional is not None:
        return str(positional)
    if flagged is not None:
        return str(flagged)
    return "-"


def _paths_alias(first: Path, second: Path) -> bool:
    if first == second:
        return True
    if first.exists() and second.exists():
        try:
            return os.path.samefile(first, second)
        except OSError:
            return False
    return False


def _validate_out_path(out_raw: str, *, source: str) -> Path:
    out_path = _validate_path_str(out_raw, label="--out")
    if source != "-":
        input_path = _validate_path_str(source, label="input path")
        if _paths_alias(input_path, out_path):
            raise _InputError(
                f"--out ({out_path}) must not alias the input file ({input_path})"
            )
    return out_path


def _read_json_payload(source: str) -> Any:
    if source == "-":
        raw = sys.stdin.read()
        if not raw or not raw.strip():
            raise _InputError("stdin is empty; provide a JSON workflow payload")
    else:
        path = _validate_path_str(source, label="input path")
        if not path.exists():
            raise _InputError(f"input file not found: {path}")
        if not path.is_file():
            raise _InputError(f"input path is not a file: {path}")
        try:
            raw = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise _InputError(f"invalid UTF-8 in input file {path}: {exc.reason}") from exc
        except OSError as exc:
            raise _InputError(f"failed to read input file {path}: {exc}") from exc
        if not raw or not raw.strip():
            raise _InputError(f"input file is empty: {path}")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _InputError(f"invalid JSON input: {exc.msg} (line {exc.lineno}, column {exc.colno})") from exc


def _resolve_ops_dir(raw: str | None) -> Path | None:
    if raw is None:
        return None
    return _validate_path_str(raw, label="--ops-dir")


def _to_jsonable(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _to_jsonable(value.to_dict())
    if is_dataclass(value) and not isinstance(value, type):
        return {k: _to_jsonable(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_to_jsonable(v) for v in value]
    return str(value)


def _format_json(payload: Any) -> str:
    return json.dumps(_to_jsonable(payload), indent=2, sort_keys=True)


def _emit_error(
    message: str,
    *,
    as_json: bool,
    extra: dict[str, Any] | None = None,
) -> None:
    if as_json:
        body: dict[str, Any] = {"ok": False, "error": message}
        if extra:
            body.update(extra)
        print(_format_json(body))
    else:
        print(f"error: {message}", file=sys.stderr)


def _write_json_out(out_path: Path, payload: dict[str, Any]) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    data = (_format_json(payload) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{out_path.name}.",
        suffix=".tmp",
        dir=str(out_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, out_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return out_path


def _cmd_compile(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    try:
        source = _resolve_source(args)
        target_out = _validate_out_path(args.out, source=source) if args.out else None
        payload = _read_json_payload(source)
        ops_dir = _resolve_ops_dir(args.ops_dir)
    except (_InputError, UnicodeDecodeError, OSError, ValueError, TypeError) as exc:
        _emit_error(str(exc), as_json=as_json)
        return 2

    from fractalpus.smartscripts.hybrid_workflow_compiler import (
        HybridCompilerError,
        compile_workflow,
        emit_compiler_telemetry,
    )

    repo_root = _find_repo_root()
    defer_telemetry = target_out is not None
    try:
        result = compile_workflow(
            payload,
            workflow_id=args.workflow_id,
            ops_dir=ops_dir,
            emit_telemetry=not defer_telemetry,
            repo_root=repo_root,
        )
    except (HybridCompilerError, ValueError, TypeError) as exc:
        extra: dict[str, Any] = {}
        diagnostics = getattr(exc, "diagnostics", None)
        if diagnostics:
            extra["diagnostics"] = diagnostics
        _emit_error(str(exc), as_json=as_json, extra=extra)
        return 2

    result_dict = _to_jsonable(result)
    ok = bool(result_dict.get("ok"))
    workflow_id = str(result_dict.get("workflow_id") or "unknown")
    receipt_id = str(result_dict.get("canonical_hash") or uuid.uuid4().hex[:16])

    out_path: Path | None = None
    if defer_telemetry and target_out is not None:
        if ok:
            try:
                out_path = _write_json_out(target_out, result_dict)
            except (OSError, _InputError, ValueError, TypeError) as exc:
                emit_compiler_telemetry(
                    action="compile",
                    receipt_id=receipt_id,
                    before=workflow_id,
                    after=f"write_failed:{target_out}",
                    effective=False,
                    ops_dir=ops_dir,
                    detail={"workflow_id": workflow_id, "error": str(exc)},
                )
                _emit_error(f"failed to write --out: {exc}", as_json=as_json)
                return 2
            result_dict["telemetry"] = emit_compiler_telemetry(
                action="compile",
                receipt_id=receipt_id,
                before=workflow_id,
                after=str(out_path),
                effective=True,
                ops_dir=ops_dir,
                detail={"workflow_id": workflow_id, "out_path": str(out_path)},
            )
        else:
            result_dict["telemetry"] = emit_compiler_telemetry(
                action="compile",
                receipt_id=receipt_id,
                before=workflow_id,
                after="validation_failed",
                effective=False,
                ops_dir=ops_dir,
                detail={"workflow_id": workflow_id, "out_written": False},
            )

    if as_json:
        print(_format_json(result_dict))
    else:
        schema_version = result_dict.get("schema_version", "unknown")
        gear_summary = result_dict.get("gear_summary") or {}
        violations = result_dict.get("bucket_a_violations") or []
        validation = result_dict.get("validation") or {}
        errors = validation.get("errors") or []
        if ok:
            print(f"Compiled workflow '{workflow_id}' -> {schema_version} (gears={gear_summary})")
            if out_path is not None:
                print(f"Wrote output: {out_path}")
        else:
            print(f"Compilation failed for workflow '{workflow_id}'", file=sys.stderr)
            for violation in violations:
                code = violation.get("code", "bucket_a")
                msg = violation.get("message", "")
                print(f"  BUCKET-A [{code}]: {msg}", file=sys.stderr)
            for err in errors:
                print(f"  ERROR: {err}", file=sys.stderr)
    return 0 if ok else 2


def _cmd_validate(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    try:
        source = _resolve_source(args)
        payload = _read_json_payload(source)
        ops_dir = _resolve_ops_dir(args.ops_dir)
    except (_InputError, UnicodeDecodeError, OSError, ValueError, TypeError) as exc:
        _emit_error(str(exc), as_json=as_json)
        return 2

    from fractalpus.smartscripts.hybrid_workflow_compiler import (
        HybridCompilerError,
        validate_workflow,
    )

    repo_root = _find_repo_root()
    try:
        result = validate_workflow(
            payload,
            ops_dir=ops_dir,
            emit_telemetry=True,
            repo_root=repo_root,
        )
    except (HybridCompilerError, ValueError, TypeError) as exc:
        extra: dict[str, Any] = {}
        diagnostics = getattr(exc, "diagnostics", None)
        if diagnostics:
            extra["diagnostics"] = diagnostics
        _emit_error(str(exc), as_json=as_json, extra=extra)
        return 2

    result_dict = _to_jsonable(result)
    valid = bool(result_dict.get("valid"))

    if as_json:
        print(_format_json(result_dict))
    else:
        status = "VALID" if valid else "INVALID"
        print(f"Workflow validation: {status}")
        for violation in result_dict.get("bucket_a_violations") or []:
            code = violation.get("code", "bucket_a")
            msg = violation.get("message", "")
            print(f"  BUCKET-A [{code}]: {msg}", file=sys.stderr)
        for cycle in result_dict.get("cycle_paths") or []:
            print(f"  CYCLE: {' -> '.join(str(n) for n in cycle)}", file=sys.stderr)
        for err in result_dict.get("errors") or []:
            print(f"  ERROR: {err}", file=sys.stderr)
    return 0 if valid else 2


def _cmd_explain(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    try:
        source = _resolve_source(args)
        target_out = _validate_out_path(args.out, source=source) if args.out else None
        payload = _read_json_payload(source)
        ops_dir = _resolve_ops_dir(args.ops_dir)
    except (_InputError, UnicodeDecodeError, OSError, ValueError, TypeError) as exc:
        _emit_error(str(exc), as_json=as_json)
        return 2

    from fractalpus.smartscripts.hybrid_workflow_compiler import (
        HybridCompilerError,
        emit_compiler_telemetry,
        explain_workflow,
    )

    repo_root = _find_repo_root()
    defer_telemetry = target_out is not None
    try:
        result = explain_workflow(
            payload,
            ops_dir=ops_dir,
            emit_telemetry=not defer_telemetry,
            repo_root=repo_root,
        )
    except (HybridCompilerError, ValueError, TypeError) as exc:
        extra: dict[str, Any] = {}
        diagnostics = getattr(exc, "diagnostics", None)
        if diagnostics:
            extra["diagnostics"] = diagnostics
        _emit_error(str(exc), as_json=as_json, extra=extra)
        return 2

    result_dict = _to_jsonable(result)
    valid = bool(result_dict.get("valid"))
    ok = bool(result_dict.get("ok", valid))
    passed = valid and ok
    workflow_id = str(result_dict.get("workflow_id") or "unknown")
    receipt_id = str(result_dict.get("canonical_hash") or uuid.uuid4().hex[:16])

    out_path: Path | None = None
    if defer_telemetry and target_out is not None:
        if passed:
            try:
                out_path = _write_json_out(target_out, result_dict)
            except (OSError, _InputError, ValueError, TypeError) as exc:
                emit_compiler_telemetry(
                    action="explain",
                    receipt_id=receipt_id,
                    before=workflow_id,
                    after=f"write_failed:{target_out}",
                    effective=False,
                    ops_dir=ops_dir,
                    detail={"workflow_id": workflow_id, "error": str(exc)},
                )
                _emit_error(f"failed to write --out: {exc}", as_json=as_json)
                return 2
            result_dict["telemetry"] = emit_compiler_telemetry(
                action="explain",
                receipt_id=receipt_id,
                before=workflow_id,
                after=str(out_path),
                effective=True,
                ops_dir=ops_dir,
                detail={"workflow_id": workflow_id, "out_path": str(out_path)},
            )
        else:
            result_dict["telemetry"] = emit_compiler_telemetry(
                action="explain",
                receipt_id=receipt_id,
                before=workflow_id,
                after="validation_failed",
                effective=False,
                ops_dir=ops_dir,
                detail={"workflow_id": workflow_id, "out_written": False},
            )

    if as_json:
        print(_format_json(result_dict))
    else:
        summary = result_dict.get("summary") or f"valid={valid} ok={ok}"
        print(summary)
        if passed and out_path is not None:
            print(f"Wrote output: {out_path}")
        if not passed:
            for violation in result_dict.get("bucket_a_violations") or []:
                code = violation.get("code", "bucket_a")
                msg = violation.get("message", "")
                print(f"  BUCKET-A [{code}]: {msg}", file=sys.stderr)
            for cycle in result_dict.get("cycle_paths") or []:
                print(f"  CYCLE: {' -> '.join(str(n) for n in cycle)}", file=sys.stderr)
            for err in result_dict.get("errors") or []:
                print(f"  ERROR: {err}", file=sys.stderr)
    return 0 if passed else 2


def cmd_smartscript_compile(args: argparse.Namespace) -> int:
    """Entry point for ``fractalpus smartscript-compile``."""
    handler = getattr(args, "ss_compile_handler", None)
    if callable(handler):
        return int(handler(args))
    return 2


def _add_input_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "input",
        nargs="?",
        default=None,
        help="Input workflow JSON file path or '-' for stdin (default: stdin if omitted).",
    )
    parser.add_argument(
        "--input",
        dest="input_flag",
        default=None,
        help="Input workflow JSON file path or '-' for stdin.",
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``smartscript-compile`` cellular CLI subparser."""
    p_root = subparsers.add_parser(
        "smartscript-compile",
        help="Compile, validate, and explain hybrid 4-gear smartscript.v2 workflows.",
    )
    sub = p_root.add_subparsers(dest="smartscript_compile_subcommand", required=True)

    p_compile = sub.add_parser(
        "compile",
        help="Compile a workflow trace, multi-trace bundle, or DAG into smartscript.v2.",
    )
    _add_input_args(p_compile)
    p_compile.add_argument("--workflow-id", default=None, help="Override compiled workflow identifier.")
    p_compile.add_argument("--out", default=None, help="Write compiled JSON result to this path when ok.")
    p_compile.add_argument("--ops-dir", default=None, help="Optional .ops directory for ledger telemetry.")
    p_compile.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_compile.set_defaults(ss_compile_handler=_cmd_compile, func=cmd_smartscript_compile)

    p_validate = sub.add_parser(
        "validate",
        help="Validate workflow schema, typed edges, cycles, and Bucket-A safety rails.",
    )
    _add_input_args(p_validate)
    p_validate.add_argument("--ops-dir", default=None, help="Optional .ops directory for ledger telemetry.")
    p_validate.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_validate.set_defaults(ss_compile_handler=_cmd_validate, func=cmd_smartscript_compile)

    p_explain = sub.add_parser(
        "explain",
        help="Explain 4-gear routing, typed edges, parameters, and estimated savings.",
    )
    _add_input_args(p_explain)
    p_explain.add_argument("--out", default=None, help="Write explanation JSON result to this path when valid.")
    p_explain.add_argument("--ops-dir", default=None, help="Optional .ops directory for ledger telemetry.")
    p_explain.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_explain.set_defaults(ss_compile_handler=_cmd_explain, func=cmd_smartscript_compile)

    p_root.set_defaults(func=cmd_smartscript_compile)
    return p_root


COMMAND_SPEC = CommandSpec(
    name="smartscript-compile",
    help="Compile, validate, and explain hybrid 4-gear smartscript.v2 workflows.",
    register_parser=register_parser,
    handler=cmd_smartscript_compile,
    group="smartscripts",
)
