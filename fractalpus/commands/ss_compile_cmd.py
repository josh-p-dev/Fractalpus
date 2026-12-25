"""Cellular CLI command: ``fractalpus ss-compile`` (alias: ``smartscript-compile``).

Compiles ``.ops/`` JSONL traces or declarative JSON/YAML workflow specs into
validated ``smartscript.v2`` Hybrid DAG SmartScripts.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from fractalpus.commands import CommandSpec
from fractalpus.smartscripts.workflow_compiler import (
    WorkflowCompilerError,
    compile_workflow_from_traces,
    compile_workflow_spec,
    load_workflow_spec,
)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "ss-compile",
        aliases=["smartscript-compile"],
        help="Compile .ops/ traces or JSON/YAML workflow specs into smartscript.v2 Hybrid DAGs.",
    )
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument(
        "--from-traces",
        dest="from_traces",
        metavar="PATH",
        help="Path to a .ops/ JSONL trace file or directory to mine into a Hybrid DAG.",
    )
    src.add_argument(
        "--from-spec",
        dest="from_spec",
        metavar="PATH",
        help="Path to a declarative JSON or YAML workflow spec file.",
    )
    p.add_argument(
        "--out",
        dest="out",
        metavar="PATH",
        default=None,
        help="Write compiled smartscript.v2 JSON to PATH (default: stdout).",
    )
    p.add_argument(
        "--name",
        dest="name",
        default=None,
        help="Override compiled workflow plan_id.",
    )
    p.add_argument(
        "--min-occurrences",
        dest="min_occurrences",
        type=int,
        default=2,
        help="Minimum occurrences for trace-mined commands/sub-sequences (default: 2).",
    )
    p.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit compact machine-readable JSON output.",
    )
    p.add_argument(
        "--validate-only",
        dest="validate_only",
        action="store_true",
        help="Validate compilation and print a concise receipt without writing --out.",
    )
    p.set_defaults(func=cmd_ss_compile)
    return p


def cmd_ss_compile(args: argparse.Namespace) -> int:
    try:
        if getattr(args, "from_traces", None):
            result = compile_workflow_from_traces(
                args.from_traces,
                name=args.name or "mined_workflow",
                min_occurrences=int(args.min_occurrences),
            )
        else:
            spec = load_workflow_spec(args.from_spec)
            result = compile_workflow_spec(spec, name=args.name)
    except WorkflowCompilerError as exc:
        err_payload = {"ok": False, "error": str(exc)}
        if getattr(args, "as_json", False):
            print(json.dumps(err_payload, sort_keys=True))
        else:
            print(f"ss-compile error: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "validate_only", False):
        receipt = {
            "ok": True,
            "plan_id": result.plan.plan_id,
            "schema_version": result.plan.schema_version,
            "canonical_hash": result.canonical_hash,
            "stats": result.stats,
        }
        print(json.dumps(receipt, sort_keys=True, indent=None if args.as_json else 2))
        return 0

    rendered = result.to_json(indent=None if getattr(args, "as_json", False) else 2)
    out_path = getattr(args, "out", None)
    if out_path:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(rendered + "\n", encoding="utf-8")
        if getattr(args, "as_json", False):
            print(
                json.dumps(
                    {
                        "ok": True,
                        "out": str(dest),
                        "plan_id": result.plan.plan_id,
                        "canonical_hash": result.canonical_hash,
                        "stats": result.stats,
                    },
                    sort_keys=True,
                )
            )
        else:
            print(f"Wrote {result.plan.plan_id} ({result.canonical_hash[:12]}) -> {dest}")
    else:
        print(rendered)
    return 0


COMMAND_SPEC = CommandSpec(
    name="ss-compile",
    aliases=("smartscript-compile",),
    help="Compile .ops/ traces or JSON/YAML workflow specs into smartscript.v2 Hybrid DAGs.",
    register_parser=register_parser,
    handler=cmd_ss_compile,
    group="automation",
)
