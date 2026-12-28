"""Self-registering cellular CLI command: ``fractalpus compose``.

Subcommands (stdin/stdout pipeable):
- ``fractalpus compose catalog [--repo-root <path>] [--json]``
- ``fractalpus compose plan --goal <str> [--input <path|->] [--json]``
- ``fractalpus compose portal --goal <str> [--graduate] [--out <path>] [--json]``
- ``fractalpus compose verify --input <plan_json|-> [--json]``
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.smartscripts.auto_composer import (
    PortalValidationError,
    compose_portal_plan,
    discover_portal_catalog,
    graduate_portal,
    render_smartscript_v2_dag,
    validate_portal_plan,
)


def _read_json_input(source: str) -> Any:
    if source == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(source).read_text(encoding="utf-8")
    return json.loads(raw)


def _emit(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        if isinstance(payload, dict):
            for k, v in payload.items():
                print(f"{k}: {v}")
        else:
            print(payload)


def _cmd_catalog(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    catalog = discover_portal_catalog(repo_root)
    payload = {
        "repo_root": str(repo_root),
        "count": len(catalog),
        "nodes": [n.to_dict() for n in catalog],
    }
    if args.json:
        _emit(payload, as_json=True)
    else:
        print(f"Portal catalog ({len(catalog)} capabilities) @ {repo_root}")
        for node in catalog:
            status = "healthy" if node.healthy else "degraded"
            print(f"  [{node.kind:11s}] {node.id:28s} ({status}) - {node.description}")
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    catalog = discover_portal_catalog(repo_root)
    goal = args.goal
    if args.input:
        extra = _read_json_input(args.input)
        if isinstance(extra, dict) and not goal:
            goal = str(extra.get("goal", ""))
    try:
        plan = compose_portal_plan(
            goal,
            catalog,
            auto_wire=not bool(getattr(args, "offline", False)),
        )
    except PortalValidationError as exc:
        _emit({"status": "error", "error": str(exc)}, as_json=args.json)
        return 2

    payload = plan.to_dict()
    if args.json:
        _emit(payload, as_json=True)
    else:
        print(f"Portal plan: {plan.composition_id} ({len(plan.nodes)} nodes)")
        for nid in plan.topo_order:
            print(f"  -> {nid}")
    return 0


def _cmd_portal(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    catalog = discover_portal_catalog(repo_root)
    try:
        plan = compose_portal_plan(
            args.goal,
            catalog,
            auto_wire=not bool(
                getattr(args, "offline", False)
                or getattr(args, "allow_unverified_offline", False)
            ),
        )
        dag_dict = render_smartscript_v2_dag(plan, catalog=catalog)
    except PortalValidationError as exc:
        _emit({"status": "error", "error": str(exc)}, as_json=args.json)
        return 2

    result: dict[str, Any] = {
        "composition": plan.to_dict(),
        "smartscript_v2_dag": dag_dict,
    }
    if args.graduate:
        store_dir = (
            Path(args.store_dir).resolve()
            if args.store_dir
            else repo_root / ".ops" / "smartscripts"
        )
        result["graduation"] = graduate_portal(
            plan,
            store_dir,
            catalog=catalog,
            allow_unverified_offline=bool(getattr(args, "allow_unverified_offline", False)),
        )

    if args.out:
        out_path = Path(args.out).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        result["out_path"] = str(out_path)

    if args.json:
        _emit(result, as_json=True)
    else:
        print(f"Compiled portal '{plan.composition_id}' -> smartscript.v2 ({len(plan.nodes)} nodes)")
        if "graduation" in result:
            grad = result["graduation"]
            if grad.get("graduated"):
                print(f"Graduated to: {grad['path']}")
            else:
                print(f"Graduation {grad.get('status')} ({grad.get('outcome')}): {grad.get('reason')}")
        if "out_path" in result:
            print(f"Wrote output: {result['out_path']}")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    catalog = discover_portal_catalog(repo_root)
    raw = _read_json_input(args.input)
    plan_data = raw.get("composition", raw) if isinstance(raw, dict) else raw
    report = validate_portal_plan(plan_data, catalog=catalog, raise_on_error=False)
    payload = report.to_dict()
    if args.json:
        _emit(payload, as_json=True)
    else:
        status = "VALID" if report.valid else "INVALID"
        print(f"Portal verification: {status} (depth={report.composition_depth})")
        for err in report.errors:
            print(f"  ERROR: {err}")
        for warn in report.warnings:
            print(f"  WARN: {warn}")
    return 0 if report.valid else 2


def cmd_compose(args: argparse.Namespace) -> int:
    handler = getattr(args, "compose_handler", None)
    if callable(handler):
        return int(handler(args))
    return 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_compose = subparsers.add_parser(
        "compose",
        help="Auto-Composer: discover, synthesize, compile, verify, and graduate SmartScript portals.",
    )
    sub = p_compose.add_subparsers(dest="compose_subcommand", required=True)

    p_cat = sub.add_parser("catalog", help="List discoverable SmartScript, CLI, and Blood portals.")
    p_cat.add_argument("--repo-root", default=None, help="Repository root path.")
    p_cat.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_cat.set_defaults(compose_handler=_cmd_catalog, func=cmd_compose)

    p_plan = sub.add_parser("plan", help="Synthesize a PortalCompositionV1 DAG for a goal.")
    p_plan.add_argument("--goal", required=True, help="Natural-language composition goal.")
    p_plan.add_argument("--repo-root", default=None, help="Repository root path.")
    p_plan.add_argument("--input", default=None, help="Optional JSON input file or '-' for stdin.")
    p_plan.add_argument(
        "--offline",
        action="store_true",
        help="Disable auto-detected OpenRouter :floor S2 and hosted Jev 1.16.0 appraisal.",
    )
    p_plan.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_plan.set_defaults(compose_handler=_cmd_plan, func=cmd_compose)

    p_portal = sub.add_parser(
        "portal",
        help="Synthesize, compile to smartscript.v2 DAG, and optionally graduate a portal.",
    )
    p_portal.add_argument("--goal", required=True, help="Natural-language composition goal.")
    p_portal.add_argument("--repo-root", default=None, help="Repository root path.")
    p_portal.add_argument("--graduate", action="store_true", help="Graduate into .ops/smartscripts/.")
    p_portal.add_argument(
        "--allow-unverified-offline",
        action="store_true",
        help="Allow graduating a clause-covered offline plan without hosted Jev approval.",
    )
    p_portal.add_argument("--store-dir", default=None, help="Custom store dir for graduation.")
    p_portal.add_argument(
        "--offline",
        action="store_true",
        help="Disable auto-detected OpenRouter :floor S2 and hosted Jev 1.16.0 appraisal.",
    )
    p_portal.add_argument("--out", default=None, help="Optional output JSON file path.")
    p_portal.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_portal.set_defaults(compose_handler=_cmd_portal, func=cmd_compose)

    p_verify = sub.add_parser("verify", help="Verify a PortalCompositionV1 JSON via Gear-0 S0.")
    p_verify.add_argument("--input", required=True, help="Plan JSON file path or '-' for stdin.")
    p_verify.add_argument("--repo-root", default=None, help="Repository root path.")
    p_verify.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_verify.set_defaults(compose_handler=_cmd_verify, func=cmd_compose)

    p_compose.set_defaults(func=cmd_compose)
    return p_compose


COMMAND_SPEC = CommandSpec(
    name="compose",
    help="Auto-Composer: recursive SmartScripts-calling-SmartScripts via typed JSON portals.",
    register_parser=register_parser,
    handler=cmd_compose,
    group="automation",
)
