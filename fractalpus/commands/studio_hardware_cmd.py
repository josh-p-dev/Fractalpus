"""Drop-in CLI command cell: ``fractalpus studio-hardware``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    detect_heavy_app_binaries,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.heavy_app_discovery import (
    SUPPORTED_HEAVY_APPS,
    discover_all_heavy_apps,
)
from fractalpus.ghost_hands.studio_hardware_workflow import (
    EXECUTION_PLANES,
    build_studio_workflow_plan,
    run_studio_hardware_workflow,
)


def _parse_apps(raw: str | None) -> tuple[str, ...]:
    if not raw or not raw.strip():
        return SUPPORTED_HEAVY_APPS
    parts = tuple(p.strip().lower() for p in raw.split(",") if p.strip())
    return parts or SUPPORTED_HEAVY_APPS


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "action",
        choices=("discover", "plan", "run", "verify-receipt"),
        help="Action to execute: discover, plan, run, or verify-receipt.",
    )
    parser.add_argument(
        "--apps",
        type=str,
        default=None,
        help=f"Comma-separated app IDs (default: {','.join(SUPPORTED_HEAVY_APPS)}).",
    )
    parser.add_argument(
        "--plane",
        choices=EXECUTION_PLANES,
        default=EXECUTION_PLANES[0],
        help="Isolated execution plane for plan/run.",
    )
    parser.add_argument(
        "--probe-version",
        action="store_true",
        default=False,
        help="Attempt safe --version probing during discover.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-verify",
        action="store_true",
        default=False,
        help="Run workflow in dry-verify mode without live OS injection.",
    )
    mode_group.add_argument(
        "--live",
        action="store_true",
        default=False,
        help="Run workflow in live hardware-input mode.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Output directory inside .ops/captures/ for receipts and HUD proof frames.",
    )
    parser.add_argument(
        "--receipt",
        type=Path,
        default=None,
        help="Path to a signed PurityReceiptChain JSON file (for verify-receipt).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON to stdout.",
    )


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "studio-hardware",
        help="Universal heavy-app discovery and Canon Law 1 hardware-input studio workflow runner.",
    )
    _add_arguments(p)
    p.set_defaults(func=cmd_studio_hardware)
    return p


def _format_discover_human(payload: dict[str, Any]) -> str:
    lines = ["Heavy-App Discovery:"]
    apps = payload.get("apps", {})
    if isinstance(apps, dict):
        for app_id, info in apps.items():
            if isinstance(info, dict):
                lines.append(
                    f"  - {app_id}: status={info.get('status')} "
                    f"source={info.get('discovery_source')} "
                    f"version={info.get('version') or '-'} "
                    f"path={info.get('binary_path') or '-'}"
                )
    return "\n".join(lines)


def _format_plan_human(plan_dict: dict[str, Any]) -> str:
    steps = plan_dict.get("steps", [])
    lines = [
        f"Studio Hardware Workflow Plan (plane={plan_dict.get('plane')}, isolated={plan_dict.get('isolated')})",
        f"Apps: {', '.join(plan_dict.get('apps', []))}",
        f"Steps: {len(steps) if isinstance(steps, list) else 0}",
    ]
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict):
                lines.append(
                    f"  - [{step.get('app_id')}] {step.get('step_id')}: "
                    f"{step.get('action_kind')} via {step.get('input_backend')}"
                )
    return "\n".join(lines)


def _format_run_human(result: dict[str, Any]) -> str:
    lines = [
        f"Studio Hardware Workflow Run (ok={result.get('ok')}, live_verified={result.get('live_verified')})",
        f"Plane: {result.get('plane')} (isolated={result.get('isolated')})",
        f"Purity Chain Verified: {result.get('purity_chain_verified')}",
        f"Receipt Path: {result.get('purity_receipt_path') or '-'}",
    ]
    stages = result.get("stages", [])
    if isinstance(stages, list):
        for stage in stages:
            if isinstance(stage, dict):
                lines.append(
                    f"  - {stage.get('app_id')}: status={stage.get('status')}"
                )
    return "\n".join(lines)


def cmd_studio_hardware(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "as_json", False))
    action = str(getattr(args, "action", "discover"))
    apps = _parse_apps(getattr(args, "apps", None))
    plane = str(getattr(args, "plane", EXECUTION_PLANES[0]))

    try:
        if action == "discover":
            probe_version = bool(getattr(args, "probe_version", False))
            discovered = discover_all_heavy_apps(apps, probe_version=probe_version)
            compat = detect_heavy_app_binaries(apps)
            payload: dict[str, Any] = {
                "ok": True,
                "action": "discover",
                "apps": {k: v.to_dict() for k, v in discovered.items()},
                "compat_crucible_check": {k: v.to_dict() for k, v in compat.items()},
            }
            if as_json:
                print(json.dumps(payload, indent=2, sort_keys=True, default=str))
            else:
                print(_format_discover_human(payload))
            return 0

        if action == "plan":
            plan = build_studio_workflow_plan(apps=apps, plane=plane, isolated=True)
            plan_dict = plan.to_dict()
            if as_json:
                print(json.dumps(plan_dict, indent=2, sort_keys=True, default=str))
            else:
                print(_format_plan_human(plan_dict))
            return 0

        if action == "run":
            is_live = bool(getattr(args, "live", False)) and not bool(getattr(args, "dry_verify", False))
            output_dir = getattr(args, "output_dir", None)
            result = run_studio_hardware_workflow(
                apps=apps,
                plane=plane,
                isolated=True,
                live=is_live,
                output_dir=output_dir,
            )
            if as_json:
                print(json.dumps(result, indent=2, sort_keys=True, default=str))
            else:
                print(_format_run_human(result))
            return 0 if result.get("purity_chain_verified") else 1

        if action == "verify-receipt":
            receipt_path = getattr(args, "receipt", None)
            if receipt_path is None:
                msg = "--receipt <path> is required for verify-receipt"
                if as_json:
                    print(json.dumps({"ok": False, "verified": False, "reason": msg}, indent=2))
                else:
                    print(f"studio-hardware verify-receipt failed: {msg}", file=sys.stderr)
                return 1
            data = json.loads(Path(receipt_path).read_text(encoding="utf-8"))
            verified, reason = verify_purity_receipt_chain(data)
            out = {
                "ok": bool(verified),
                "verified": bool(verified),
                "reason": reason,
                "receipt_path": str(receipt_path),
            }
            if as_json:
                print(json.dumps(out, indent=2, sort_keys=True))
            else:
                print(f"verify-receipt: verified={verified} reason={reason} path={receipt_path}")
            return 0 if verified else 1

        raise ValueError(f"Unsupported action: {action!r}")
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, indent=2))
        else:
            print(f"studio-hardware failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


COMMAND_SPEC = CommandSpec(
    name="studio-hardware",
    help="Universal heavy-app discovery and Canon Law 1 hardware-input studio workflow runner.",
    register_parser=register_parser,
    handler=cmd_studio_hardware,
    group="diagnostics",
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus studio-hardware",
        description="Universal heavy-app discovery and Canon Law 1 hardware-input studio workflow runner.",
    )
    _add_arguments(parser)
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    return cmd_studio_hardware(args)


if __name__ == "__main__":
    raise SystemExit(main())
