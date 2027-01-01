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
from fractalpus.fleet import rollback_wave as fleet_rollback
from fractalpus.fleet import run_wave as fleet_run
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
    shared_leases = result.get("shared_leases", [])
    if shared_leases:
        lines.append(f"  Shared leases: {', '.join(shared_leases)}")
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
            elif repo.get("halted_by"):
                extra = f" (halted by: {', '.join(repo['halted_by'])})"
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


def _format_run(result: dict[str, Any]) -> str:
    lines: list[str] = []
    title = result.get("name") or "fleet"
    status_label = "OK" if result.get("ok") else "FAIL"
    mode = " (dry-run)" if result.get("dry_run") else ""
    lines.append(f"[{status_label}] Fleet run: {title}{mode} run_id={result.get('run_id', '')}")
    for key, label in (
        ("merged_repos", "Merged"),
        ("failed_repos", "Failed"),
        ("rolled_back_repos", "Rolled back"),
        ("halted_repos", "Halted"),
        ("skipped_repos", "Skipped"),
    ):
        vals = result.get(key) or []
        if vals:
            lines.append(f"  {label}: {', '.join(vals)}")
    repos = result.get("repos", {})
    if isinstance(repos, dict):
        for wave_idx, wave in enumerate(result.get("waves", [])):
            lines.append(f"  Wave {wave_idx}:")
            for name in wave:
                entry = repos.get(name, {})
                outcome = entry.get("outcome", "")
                err = f" — {entry['error']}" if entry.get("error") else ""
                lines.append(f"    - {name}: status={entry.get('status', 'unknown')} outcome={outcome}{err}")
    if result.get("state_path"):
        lines.append(f"  State: {result['state_path']}")
    return "\n".join(lines)


def _format_rollback(result: dict[str, Any]) -> str:
    lines: list[str] = []
    status_label = "OK" if result.get("ok") else "FAIL"
    lines.append(f"[{status_label}] Fleet rollback")
    for key, label in (
        ("failed_repos", "Failed roots"),
        ("rolled_back_repos", "Rolled back"),
        ("halted_repos", "Halted"),
    ):
        vals = result.get(key) or []
        if vals:
            lines.append(f"  {label}: {', '.join(vals)}")
    reclaimed = result.get("reclaimed_leases") or []
    lines.append(f"  Reclaimed leases: {len(reclaimed)}")
    if result.get("state_path"):
        lines.append(f"  State: {result['state_path']}")
    return "\n".join(lines)


def cmd_fleet(args: argparse.Namespace) -> int:
    action = getattr(args, "fleet_action", None)
    manifest_path = getattr(args, "manifest", None)
    as_json = bool(getattr(args, "json", False))

    if not action:
        print(
            "Error: missing fleet subcommand (expected one of: plan, status, verify, run, rollback)",
            file=sys.stderr,
        )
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
            result = fleet_status(manifest, state_path=getattr(args, "state", None))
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

    if action in {"run", "wave"}:
        try:
            result = fleet_run(
                manifest,
                lease_dir=getattr(args, "lease_dir", None),
                state_path=getattr(args, "state", None),
                owner_cid=getattr(args, "owner_cid", "fleet-coordinator"),
                lease_ttl_seconds=float(getattr(args, "lease_ttl", 300.0)),
                fail_fast=not bool(getattr(args, "no_fail_fast", False)),
                dry_run=bool(getattr(args, "dry_run", False)),
            )
        except FleetManifestError as exc:
            violations = [v.to_dict() for v in getattr(exc, "violations", ())]
            payload = {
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
            print(_format_run(result))
        return 0 if result["ok"] else 1

    if action in {"rollback", "halt"}:
        try:
            result = fleet_rollback(
                manifest,
                state_path=getattr(args, "state", None),
                failed_repos=getattr(args, "failed_repo", None),
                lease_dir=getattr(args, "lease_dir", None),
                owner_cid=getattr(args, "owner_cid", "fleet-rollback"),
            )
        except FleetManifestError as exc:
            if as_json:
                _emit_json({"ok": False, "errors": [str(exc)]})
            else:
                print(f"[FAIL] {exc}", file=sys.stderr)
            return 1
        if as_json:
            _emit_json(result)
        else:
            print(_format_rollback(result))
        return 0 if result["ok"] else 1

    if action == "organs":
        from fractalpus.commands.fleet_pack_heal_cmd import (
            DEPOT_CI_FAILURE_TRIAGE_URI,
            DEPOT_HYGIENE_SCRUBBER_URI,
        )
        from fractalpus.federation.bridge import list_imported_smartscripts
        from fractalpus.federation.compounding_crucible import run_compounding_crucible
        from fractalpus.federation.consent import check_repo_consent
        from fractalpus.fleet.cross_project_handoff import TaskHandoffEnvelope
        from fractalpus.fleet.self_healer import classify_ci_failure

        _emit_json({
            "federation_bridge": list_imported_smartscripts.__name__,
            "federation_compounding_crucible": run_compounding_crucible.__name__,
            "federation_consent": check_repo_consent.__name__,
            "fleet_cross_project_handoff": TaskHandoffEnvelope.__name__,
            "fleet_self_healer": classify_ci_failure.__name__,
            "depot_hooks": [
                DEPOT_HYGIENE_SCRUBBER_URI,
                DEPOT_CI_FAILURE_TRIAGE_URI,
            ],
        })
        return 0

    print(f"Error: unknown fleet subcommand '{action}'", file=sys.stderr)
    return 2


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_fleet = subparsers.add_parser(
        "fleet",
        help="Orchestrate multi-repo fleet manifests (plan, status, verify, run, rollback).",
    )
    fleet_sub = p_fleet.add_subparsers(dest="fleet_action")

    sp_plan = fleet_sub.add_parser(
        "plan",
        help="Validate DAG, check airgap invariants, and compute topological rollout waves.",
    )
    sp_plan.add_argument("--manifest", required=True, help="Path to fleet manifest JSON (or YAML) file.")
    sp_plan.add_argument("--json", action="store_true", help="Output JSON.")
    sp_plan.set_defaults(func=cmd_fleet)

    sp_status = fleet_sub.add_parser(
        "status",
        help="Show unified rollout status per wave and per repository.",
    )
    sp_status.add_argument("--manifest", required=True, help="Path to fleet manifest JSON (or YAML) file.")
    sp_status.add_argument("--state", default=None, help="Optional path to persisted wave run state JSON.")
    sp_status.add_argument("--json", action="store_true", help="Output JSON.")
    sp_status.set_defaults(func=cmd_fleet)

    sp_verify = fleet_sub.add_parser(
        "verify",
        help="Verify DAG acyclicity, airgap invariants, and rollout ordering.",
    )
    sp_verify.add_argument("--manifest", required=True, help="Path to fleet manifest JSON (or YAML) file.")
    sp_verify.add_argument("--json", action="store_true", help="Output JSON.")
    sp_verify.set_defaults(func=cmd_fleet)

    sp_run = fleet_sub.add_parser(
        "run",
        aliases=["wave"],
        help="Execute a fleet DAG wave-by-wave with fenced resource leases.",
    )
    sp_run.add_argument("--manifest", required=True, help="Path to fleet manifest JSON (or YAML) file.")
    sp_run.add_argument("--lease-dir", default=None, help="Directory for resource lease files.")
    sp_run.add_argument("--state", default=None, help="Optional path to persist atomic wave run state JSON.")
    sp_run.add_argument("--owner-cid", default="fleet-coordinator", help="Owner CID prefix for acquired leases.")
    sp_run.add_argument("--lease-ttl", type=float, default=300.0, help="Default lease TTL in seconds.")
    sp_run.add_argument("--no-fail-fast", action="store_true", help="Continue independent waves after a failure.")
    sp_run.add_argument("--dry-run", action="store_true", help="Plan and record lanes without leases or execution.")
    sp_run.add_argument("--json", action="store_true", help="Output JSON.")
    sp_run.set_defaults(func=cmd_fleet)

    sp_rollback = fleet_sub.add_parser(
        "rollback",
        aliases=["halt"],
        help="Roll back failed fleet repos and halt/roll back downstream dependents.",
    )
    sp_rollback.add_argument("--manifest", required=True, help="Path to fleet manifest JSON (or YAML) file.")
    sp_rollback.add_argument("--state", default=None, help="Optional path to persisted wave run state JSON.")
    sp_rollback.add_argument(
        "--failed-repo",
        action="append",
        default=None,
        help="Explicit failed repository root (repeatable).",
    )
    sp_rollback.add_argument("--lease-dir", default=None, help="Directory for resource lease files.")
    sp_rollback.add_argument("--owner-cid", default="fleet-rollback", help="Owner CID for rollback receipts.")
    sp_rollback.add_argument("--json", action="store_true", help="Output JSON.")
    sp_rollback.set_defaults(func=cmd_fleet)

    p_fleet.set_defaults(func=cmd_fleet)
    return p_fleet


COMMAND_SPEC = CommandSpec(
    name="fleet",
    help="Orchestrate multi-repo fleet manifests (plan, status, verify, run, rollback).",
    register_parser=register_parser,
    handler=cmd_fleet,
    group="ops",
)
