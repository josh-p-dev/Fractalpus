"""Cellular CLI command: ``fractalpus fleet``."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.fleet import (
    FleetManifestError,
    load_manifest,
)
from fractalpus.fleet import plan as fleet_plan
from fractalpus.fleet import status as fleet_status
from fractalpus.fleet import verify as fleet_verify


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=False))


def _format_plan(result: dict[str, Any]) -> str:
    lines: list[str] = []
    title = result.get("name") or "fleet"
    status_label = "OK" if result.get("ok") else "FAIL"
    lines.append(
        f"[{status_label}] Fleet plan: {title} "
        f"({result.get('repo_count', 0)} repos, {result.get('wave_count', 0)} waves)"
    )
    for idx, wave in enumerate(result.get("waves", [])):
        lines.append(f"  Wave {idx}: {', '.join(wave)}")
    violations = result.get("airgap_violations", [])
    if violations:
        lines.append("Airgap violations:")
        for v in violations:
            lines.append(f"  - [{v['kind']}] {v['detail']}")
    return "\n".join(lines)


def _format_status(result: dict[str, Any]) -> str:
    lines: list[str] = []
    title = result.get("name") or "fleet"
    lines.append(
        f"Fleet status: {title} "
        f"({result.get('repo_count', 0)} repos, {result.get('wave_count', 0)} waves)"
    )
    summary = result.get("summary", {})
    if summary:
        parts = [f"{k}={v}" for k, v in summary.items()]
        lines.append("  Summary: " + ", ".join(parts))
    for wave_entry in result.get("waves", []):
        lines.append(f"  Wave {wave_entry['wave']}:")
        for repo in wave_entry.get("repos", []):
            extra = ""
            if repo.get("waiting_on"):
                extra = f" (waiting on: {', '.join(repo['waiting_on'])})"
            lines.append(
                f"    - {repo['name']} [{repo['visibility']}] "
                f"status={repo['status']} state={repo['state']}{extra}"
            )
    violations = result.get("airgap_violations", [])
    if violations:
        lines.append("Airgap violations:")
        for v in violations:
            lines.append(f"  - [{v['kind']}] {v['detail']}")
    return "\n".join(lines)


def _format_verify(result: dict[str, Any]) -> str:
    lines: list[str] = []
    status_label = "OK" if result.get("ok") else "FAIL"
    lines.append(f"[{status_label}] Fleet verify")
    for err in result.get("errors", []):
        lines.append(f"  - {err}")
    if result.get("ok") and result.get("waves"):
        for idx, wave in enumerate(result["waves"]):
            lines.append(f"  Wave {idx}: {', '.join(wave)}")
    return "\n".join(lines)


def cmd_fleet(args: argparse.Namespace) -> int:
    action = getattr(args, "fleet_action", None)
    manifest_path = getattr(args, "manifest", None)
    as_json = bool(getattr(args, "json", False))

    if not action:
        print("Error: missing fleet subcommand (expected one of: plan, status, verify)", file=sys.stderr)
        return 2

    try:
        manifest = load_manifest(manifest_path)
    except FleetManifestError as exc:
        if as_json:
            _emit_json({"ok": False, "errors": [str(exc)]})
        else:
            print(f"[FAIL] {exc}", file=sys.stderr)
        return 1

    if action == "plan":
        try:
            result = fleet_plan(manifest, strict=True)
        except FleetManifestError as exc:
            violations = [v.to_dict() for v in getattr(exc, "violations", ())]
            payload: dict[str, Any] = {
                "ok": False,
                "errors": [str(exc)],
                "airgap_violations": violations,
            }
            if as_json:
                _emit_json(payload)
            else:
                print(f"[FAIL] {exc}", file=sys.stderr)
                for v in violations:
                    print(f"  - [{v['kind']}] {v['detail']}", file=sys.stderr)
            return 1
        if as_json:
            _emit_json(result)
        else:
            print(_format_plan(result))
        return 0 if result["ok"] else 1

    if action == "status":
        try:
            result = fleet_status(manifest)
        except FleetManifestError as exc:
            if as_json:
                _emit_json({"ok": False, "errors": [str(exc)]})
            else:
                print(f"[FAIL] {exc}", file=sys.stderr)
            return 1
        if as_json:
            _emit_json(result)
        else:
            print(_format_status(result))
        return 0 if result["ok"] else 1

    if action == "verify":
        result = fleet_verify(manifest)
        if as_json:
            _emit_json(result)
        else:
            print(_format_verify(result))
        return 0 if result["ok"] else 1

    print(f"Error: unknown fleet subcommand '{action}'", file=sys.stderr)
    return 2


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_fleet = subparsers.add_parser(
        "fleet",
        help="Orchestrate multi-repo fleet manifests (plan, status, verify).",
    )
    fleet_sub = p_fleet.add_subparsers(dest="fleet_action")

    for sub_name, sub_help in (
        ("plan", "Validate DAG, check airgap invariants, and compute topological rollout waves."),
        ("status", "Show unified rollout status per wave and per repository."),
        ("verify", "Verify DAG acyclicity, airgap invariants, and rollout ordering."),
    ):
        sp = fleet_sub.add_parser(sub_name, help=sub_help)
        sp.add_argument("--manifest", required=True, help="Path to fleet manifest JSON (or YAML) file.")
        sp.add_argument("--json", action="store_true", help="Output JSON.")
        sp.set_defaults(func=cmd_fleet)

    p_fleet.set_defaults(func=cmd_fleet)
    return p_fleet


COMMAND_SPEC = CommandSpec(
    name="fleet",
    help="Orchestrate multi-repo fleet manifests (plan, status, verify).",
    register_parser=register_parser,
    handler=cmd_fleet,
    group="ops",
)
