"""Cellular CLI command: ``fractalpus distill-mind compile|validate|list``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.pilots.distill_mind.blueprint_compiler import (
    DEFAULT_BLUEPRINTS_REL_DIR,
    _atomic_write_text,
    compile_blueprint,
    list_blueprints,
    save_blueprint,
    validate_blueprint,
)


def _read_json_input(input_path: str | None) -> dict[str, Any]:
    if input_path == "-" or (input_path is None and not sys.stdin.isatty()):
        raw = sys.stdin.read().lstrip("\ufeff")
    elif input_path:
        raw = Path(input_path).read_text(encoding="utf-8-sig")
    else:
        raise ValueError("Provide --input <path|-> or pipe JSON on stdin.")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("JSON input root must be an object.")
    return parsed


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def cmd_distill_mind(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "distill_mind_cmd", None) or "list"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "compile":
        try:
            task_spec = _read_json_input(getattr(args, "input", None))
            receipt = compile_blueprint(
                task_spec,
                blueprint_id=getattr(args, "blueprint_id", None),
                max_turns=getattr(args, "max_turns", None),
                task_kind=getattr(args, "task_kind", None),
                redact_egress=not bool(getattr(args, "no_redact", False)),
            )
            saved_path: str | None = None
            output_path = getattr(args, "output", None)
            store_dir = getattr(args, "store_dir", None)
            if receipt.validation.ok:
                if output_path:
                    out_file = Path(output_path)
                    _atomic_write_text(out_file, receipt.blueprint.to_json(indent=2) + "\n")
                    saved_path = str(out_file)
                elif store_dir:
                    saved_path = str(save_blueprint(receipt.blueprint, store_dir=store_dir))
            payload = {
                "command": "compile",
                "saved_path": saved_path,
                **receipt.to_dict(),
            }
            _emit(payload, as_json=as_json)
            return 0 if receipt.validation.ok else 1
        except Exception as exc:
            _emit({"command": "compile", "ok": False, "error": str(exc)}, as_json=as_json)
            return 1

    if subcmd == "validate":
        try:
            raw_bp = _read_json_input(getattr(args, "input", None))
            result = validate_blueprint(raw_bp)
            _emit({"command": "validate", **result.to_dict()}, as_json=as_json)
            return 0 if result.ok else 1
        except Exception as exc:
            _emit({"command": "validate", "ok": False, "error": str(exc)}, as_json=as_json)
            return 1

    if subcmd == "list":
        store_dir = getattr(args, "store_dir", None) or DEFAULT_BLUEPRINTS_REL_DIR
        entries = list_blueprints(store_dir)
        _emit(
            {
                "command": "list",
                "store_dir": str(store_dir),
                "count": len(entries),
                "blueprints": entries,
            },
            as_json=as_json,
        )
        return 0

    _emit({"command": str(subcmd), "ok": False, "error": f"Unknown subcommand: {subcmd}"}, as_json=as_json)
    return 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "distill-mind",
        help="Compile, validate, and list standalone 1-5 turn MicroMindBlueprintV1 specs.",
    )
    nested = p_root.add_subparsers(dest="distill_mind_cmd")

    p_compile = nested.add_parser(
        "compile",
        help="Compile a recurring task trace/spec JSON into a MicroMindBlueprintV1.",
    )
    p_compile.add_argument("--input", "-i", default=None, help="Path to task spec JSON (or '-' for stdin).")
    p_compile.add_argument("--output", "-o", default=None, help="Write compiled blueprint JSON to this file.")
    p_compile.add_argument("--store-dir", default=None, help="Persist blueprint JSON into this directory.")
    p_compile.add_argument("--blueprint-id", default=None, help="Override generated blueprint_id.")
    p_compile.add_argument("--task-kind", default=None, help="Override inferred task_kind preset.")
    p_compile.add_argument("--max-turns", type=int, default=None, help="Bounded turn limit (1..5).")
    p_compile.add_argument("--no-redact", action="store_true", help="Disable egress redaction during compile.")
    p_compile.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_compile.set_defaults(func=cmd_distill_mind)

    p_validate = nested.add_parser(
        "validate",
        help="Validate a MicroMindBlueprintV1 JSON file fail-closed.",
    )
    p_validate.add_argument("--input", "-i", default=None, help="Path to blueprint JSON (or '-' for stdin).")
    p_validate.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_validate.set_defaults(func=cmd_distill_mind)

    p_list = nested.add_parser(
        "list",
        help="List compiled MicroMindBlueprintV1 specs in a blueprint store directory.",
    )
    p_list.add_argument(
        "--store-dir",
        default=DEFAULT_BLUEPRINTS_REL_DIR,
        help="Directory containing blueprint JSON files.",
    )
    p_list.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_list.set_defaults(func=cmd_distill_mind)

    p_root.set_defaults(func=cmd_distill_mind)
    return p_root


COMMAND_SPEC = CommandSpec(
    name="distill-mind",
    help="Compile, validate, and list standalone 1-5 turn MicroMindBlueprintV1 specs.",
    register_parser=register_parser,
    handler=cmd_distill_mind,
    group="sovereign",
)
