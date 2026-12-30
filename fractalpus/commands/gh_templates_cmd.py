"""Drop-in CLI command cell: ``fractalpus gh-templates``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.seat_template_registry import (
    discover_templates,
    estimate_concurrency,
    probe_system_resources,
    render_template_plan,
    validate_all_templates,
)


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-templates",
        help="List, validate, and render Ghost Seat container templates.",
    )
    action_parsers = parser.add_subparsers(dest="action", required=True)

    list_parser = action_parsers.add_parser(
        "list",
        help="List discovered Ghost Seat templates and dynamic concurrency estimates.",
    )
    list_parser.add_argument(
        "--templates-dir",
        default=None,
        help="Override path to docker/ghost_seat_templates directory.",
    )
    list_parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    validate_parser = action_parsers.add_parser(
        "validate",
        help="Validate Ghost Seat templates fail-closed (exit 3 on Canon Law 1 violation).",
    )
    validate_parser.add_argument(
        "--template",
        default=None,
        help="Validate a single template ID instead of all templates.",
    )
    validate_parser.add_argument(
        "--templates-dir",
        default=None,
        help="Override path to docker/ghost_seat_templates directory.",
    )
    validate_parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    render_parser = action_parsers.add_parser(
        "render",
        help="Render dry-run docker build and docker run commands for a template.",
    )
    render_parser.add_argument("--template", required=True, help="Template ID to render.")
    render_parser.add_argument("--tag", default=None, help="Override image tag.")
    render_parser.add_argument(
        "--no-gpu",
        action="store_true",
        help="Disable --gpus all in rendered docker run command.",
    )
    render_parser.add_argument(
        "--templates-dir",
        default=None,
        help="Override path to docker/ghost_seat_templates directory.",
    )
    render_parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    parser.set_defaults(func=cmd_gh_templates)
    return parser


def _resolve_dir(raw: str | None) -> Path | None:
    return Path(raw).expanduser() if raw else None


def _cmd_list(args: argparse.Namespace) -> int:
    templates_dir = _resolve_dir(args.templates_dir)
    resources = probe_system_resources()
    templates = discover_templates(templates_dir=templates_dir)
    rows = []
    for spec in templates:
        estimate = estimate_concurrency(spec, resources=resources)
        row = spec.to_dict()
        row["concurrency"] = estimate.to_dict()
        rows.append(row)

    payload = {
        "ok": True,
        "resources": resources.to_dict(),
        "templates": rows,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"System resources: available_ram_mb={resources.available_ram_mb} "
            f"cpu_cores={resources.cpu_cores}"
        )
        for row in rows:
            conc = row["concurrency"]
            print(
                f"{row['id']} ({row['category']}): "
                f"recommended_seats={conc['recommended_concurrent_seats']} "
                f"(constraint={conc['governing_constraint']})"
            )
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    templates_dir = _resolve_dir(args.templates_dir)
    report = validate_all_templates(
        templates_dir=templates_dir,
        template_id=args.template,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for item in report["results"]:
            status = "OK" if item["ok"] else "FAIL"
            print(f"{status}: {item['template_id']} (exit={item['exit_code']})")
            for violation in item["violations"]:
                print(f"  - {violation}", file=sys.stderr)
    return int(report["exit_code"])


def _cmd_render(args: argparse.Namespace) -> int:
    templates_dir = _resolve_dir(args.templates_dir)
    templates = discover_templates(templates_dir=templates_dir)
    match = next((spec for spec in templates if spec.id == args.template), None)
    if match is None:
        err = {"ok": False, "error": f"Template not found: '{args.template}'"}
        if args.json:
            print(json.dumps(err, indent=2))
        else:
            print(f"error: {err['error']}", file=sys.stderr)
        return INPUT_PURITY_EXIT_CODE

    plan = render_template_plan(
        match,
        templates_dir=templates_dir,
        tag=args.tag,
        gpu=not bool(args.no_gpu),
    )
    payload = plan.to_dict()
    payload["ok"] = True
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(" ".join(plan.build_cmd))
        print(" ".join(plan.run_cmd))
    return 0


def cmd_gh_templates(args: argparse.Namespace) -> int:
    if args.action == "list":
        return _cmd_list(args)
    if args.action == "validate":
        return _cmd_validate(args)
    if args.action == "render":
        return _cmd_render(args)
    print(f"error: unknown action '{args.action}'", file=sys.stderr)
    return 2


COMMAND_SPEC = CommandSpec(
    name="gh-templates",
    help="List, validate, and render Ghost Seat container templates.",
    register_parser=register_parser,
    handler=cmd_gh_templates,
    group="ghost-hands",
)
