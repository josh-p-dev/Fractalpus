"""Cellular CLI command: ``fractalpus depot``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.bridges.ssdepot_client import (
    descend_context,
    explain_dag,
    list_depot_packs,
    probe_depot_capabilities,
    run_depot_pack,
    run_race,
    verify_depot_pack,
)
from fractalpus.commands import CommandSpec
from fractalpus.depot.contribution_packager import (
    ContributionPackagerError,
    QualityGateError,
    build_recombined_manifest,
    emit_local_pr_bundle,
)

_OUTBOUND_SHARE_ACTIONS: frozenset[str] = frozenset(
    {"publish", "contribute", "upload", "share", "sync", "push"}
)

_CONSENT_BYPASS_FLAGS: tuple[str, ...] = (
    "yes",
    "force",
    "auto_approve",
    "federation_opt_in",
    "skip_consent",
)


def _format_human_status(result: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    capabilities = result.get("capabilities")
    if isinstance(capabilities, dict) and capabilities:
        enabled = [str(k) for k, v in sorted(capabilities.items()) if v]
        disabled = [str(k) for k, v in sorted(capabilities.items()) if not v]
        lines.append(f"capabilities (on): {', '.join(enabled) if enabled else 'none'}")
        if disabled:
            lines.append(f"capabilities (off): {', '.join(disabled)}")
    elif isinstance(capabilities, (list, tuple)) and capabilities:
        lines.append(f"capabilities: {', '.join(str(item) for item in capabilities)}")

    for key in ("backend", "binary", "executable", "module", "source"):
        value = result.get(key)
        if value:
            lines.append(f"{key}: {value}")
    return lines


def _format_human_explain(result: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for key in ("spec", "summary", "explanation"):
        value = result.get(key)
        if value is not None and value != "":
            lines.append(f"{key}: {value}")
    for key in ("dag", "plan", "nodes", "edges"):
        value = result.get(key)
        if value is not None:
            if isinstance(value, (dict, list)):
                lines.append(f"{key}: {json.dumps(value, sort_keys=True, default=str)}")
            else:
                lines.append(f"{key}: {value}")
    return lines


def _format_human_descend(result: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for key in ("query", "path", "receipt", "summary"):
        value = result.get(key)
        if value is not None and value != "":
            if isinstance(value, (dict, list)):
                lines.append(f"{key}: {json.dumps(value, sort_keys=True, default=str)}")
            else:
                lines.append(f"{key}: {value}")
    for key in ("context", "matches", "results"):
        value = result.get(key)
        if value is not None:
            if isinstance(value, (list, tuple)):
                lines.append(f"{key}: {len(value)} item(s)")
            elif isinstance(value, dict):
                lines.append(f"{key}: {json.dumps(value, sort_keys=True, default=str)}")
            elif value != "":
                lines.append(f"{key}: {value}")
    return lines


def _format_human_race(result: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    winner = result.get("winner")
    if winner is None:
        winner = result.get("winner_id")
    if winner is not None and winner != "":
        if isinstance(winner, (dict, list)):
            lines.append(f"winner: {json.dumps(winner, sort_keys=True, default=str)}")
        else:
            lines.append(f"winner: {winner}")
    else:
        lines.append("winner: none")

    for key in ("timeout_s", "elapsed_ms", "elapsed_s", "summary"):
        value = result.get(key)
        if value is not None and value != "":
            lines.append(f"{key}: {value}")
    return lines


def _parse_kv_inputs(raw_items: list[str] | None) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    for item in raw_items or ():
        if "=" not in item:
            raise ValueError(f"Invalid --input value {item!r}; expected K=V.")
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"Invalid --input key in {item!r}; key must be non-empty.")
        parsed[key] = value
    return parsed


def _format_human_list(result: dict[str, Any]) -> list[str]:
    packs = result.get("packs") or []
    count = result.get("count", len(packs) if isinstance(packs, list) else 0)
    lines = [f"packs: {count}"]
    if isinstance(packs, list):
        for item in packs:
            if isinstance(item, dict):
                pid = item.get("pack_id") or item.get("id") or item.get("name") or "?"
                meta = [
                    f"{k}={item[k]}"
                    for k in ("version", "format", "pack_format", "source")
                    if item.get(k)
                ]
                suffix = f" ({', '.join(meta)})" if meta else ""
                lines.append(f"  - {pid}{suffix}")
            else:
                lines.append(f"  - {item}")
    return lines


def _format_human_run(result: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for key in ("pack_id", "route", "status", "ok", "dry_run", "summary"):
        if key in result and result[key] is not None and result[key] != "":
            lines.append(f"{key}: {result[key]}")
    for key in ("output", "result", "depot_result"):
        value = result.get(key)
        if value is not None:
            if isinstance(value, (dict, list)):
                lines.append(f"{key}: {json.dumps(value, sort_keys=True, default=str)}")
            else:
                lines.append(f"{key}: {value}")
    return lines


def _format_human_verify(result: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for key in ("target", "ok", "valid", "verified", "status", "summary"):
        if key in result and result[key] is not None and result[key] != "":
            lines.append(f"{key}: {result[key]}")
    for key in ("errors", "warnings", "details"):
        value = result.get(key)
        if value:
            if isinstance(value, (dict, list)):
                lines.append(f"{key}: {json.dumps(value, sort_keys=True, default=str)}")
            else:
                lines.append(f"{key}: {value}")
    return lines


def _format_human(action: str, result: dict[str, Any]) -> str:
    installed = bool(result.get("installed", False))
    version = result.get("version") or result.get("ssdepot_version") or "unknown"
    lines = [f"ssdepot ({action}): installed={installed} version={version}"]

    if not installed:
        hint = result.get("missing_hint")
        if hint:
            lines.append(f"hint: {hint}")
        if action in ("list", "run", "verify"):
            if action == "list":
                lines.extend(_format_human_list(result))
            elif action == "run":
                lines.extend(_format_human_run(result))
            elif action == "verify":
                lines.extend(_format_human_verify(result))
        error = result.get("error")
        if error:
            lines.append(f"error: {error}")
        return "\n".join(lines)

    if action == "status":
        lines.extend(_format_human_status(result))
    elif action == "explain":
        lines.extend(_format_human_explain(result))
    elif action == "descend":
        lines.extend(_format_human_descend(result))
    elif action == "race":
        lines.extend(_format_human_race(result))
    elif action == "list":
        lines.extend(_format_human_list(result))
    elif action == "run":
        lines.extend(_format_human_run(result))
    elif action == "verify":
        lines.extend(_format_human_verify(result))

    error = result.get("error")
    if error:
        lines.append(f"error: {error}")
    return "\n".join(lines)


def _handle_package_contribution(args: argparse.Namespace, *, as_json: bool) -> int:
    def _emit_error(error_type: str, message: str, extra: dict[str, Any] | None = None) -> int:
        payload: dict[str, Any] = {
            "ok": False,
            "error_type": error_type,
            "message": message,
        }
        if extra:
            payload.update(extra)
        print(json.dumps(payload, indent=2, sort_keys=True) if as_json else message)
        return 1

    manifest_raw = getattr(args, "manifest", None)
    output_dir_raw = getattr(args, "output_dir", None)
    consent_raw = getattr(args, "consent_receipt", None)
    denylist_raw = getattr(args, "private_denylist", None)

    if not consent_raw:
        return _emit_error(
            "ConsentDeniedError",
            (
                "Contribution packaging requires --consent-receipt with a verbatim "
                "human-typed phrase (I CONSENT TO SHARE SMARTSCRIPTS FROM "
                "<source_repo_name> TO <target_repo>)."
            ),
        )
    if not manifest_raw:
        return _emit_error("ContributionPackagerError", "Missing required --manifest path.")
    if not output_dir_raw:
        return _emit_error("ContributionPackagerError", "Missing required --output-dir path.")

    try:
        manifest_data = json.loads(Path(str(manifest_raw)).read_text(encoding="utf-8"))
        if not isinstance(manifest_data, dict):
            return _emit_error("ContributionPackagerError", "Manifest JSON must be an object.")
        consent_data = json.loads(Path(str(consent_raw)).read_text(encoding="utf-8"))
        if not isinstance(consent_data, dict):
            return _emit_error("ConsentDeniedError", "Consent receipt JSON must be an object.")

        denylist: list[str] = []
        if denylist_raw:
            denylist_path = Path(str(denylist_raw))
            if denylist_path.is_file():
                text = denylist_path.read_text(encoding="utf-8").strip()
                if text.startswith("["):
                    parsed = json.loads(text)
                    denylist = [str(item) for item in parsed if str(item).strip()]
                else:
                    denylist = [line.strip() for line in text.splitlines() if line.strip()]
            else:
                denylist = [item.strip() for item in str(denylist_raw).split(",") if item.strip()]

        manifest = build_recombined_manifest(
            pack_id=str(manifest_data.get("pack_id") or ""),
            version=str(manifest_data.get("version") or ""),
            source_repo_name=str(manifest_data.get("source_repo_name") or ""),
            target_repo=str(manifest_data.get("target_repo") or ""),
            local_scripts=manifest_data.get("local_scripts") or (),
            depot_packs=manifest_data.get("depot_packs") or (),
            metadata=manifest_data.get("metadata"),
        )
        receipt = emit_local_pr_bundle(
            manifest,
            Path(str(output_dir_raw)),
            consent_receipt=consent_data,
            private_denylist=denylist,
        )
    except PermissionError as exc:
        return _emit_error("ConsentDeniedError", str(exc))
    except QualityGateError as exc:
        return _emit_error("QualityGateError", str(exc), {"report": exc.report.to_dict()})
    except (ContributionPackagerError, OSError, json.JSONDecodeError, ValueError) as exc:
        return _emit_error(type(exc).__name__, str(exc))

    payload = {"ok": True, **receipt.to_dict()}
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"pr bundle emitted: {receipt.bundle_dir} "
            f"(sha256={receipt.bundle_sha256}, network_action_performed={receipt.network_action_performed})"
        )
    return 0


def cmd_depot(args: argparse.Namespace) -> int:
    action = str(getattr(args, "depot_command", None) or "status")
    as_json = bool(getattr(args, "json", False))

    for flag in _CONSENT_BYPASS_FLAGS:
        if getattr(args, flag, False):
            err = {
                "ok": False,
                "error_type": "ConsentDeniedError",
                "message": f"Outbound share blocked: bypass flag '--{flag}' is forbidden.",
            }
            print(json.dumps(err, indent=2, sort_keys=True) if as_json else err["message"])
            return 1

    if action in _OUTBOUND_SHARE_ACTIONS:
        err = {
            "ok": False,
            "error_type": "ConsentDeniedError",
            "message": (
                f"Outbound depot action '{action}' is default-OFF and requires a verbatim "
                "human-typed consent receipt (I CONSENT TO SHARE SMARTSCRIPTS FROM "
                "<source_repo_name> TO <target_repo>)."
            ),
        }
        print(json.dumps(err, indent=2, sort_keys=True) if as_json else err["message"])
        return 1

    if action == "package-contribution":
        return _handle_package_contribution(args, as_json=as_json)

    rc = 0
    if action == "status":
        result = probe_depot_capabilities()
    elif action == "explain":
        result = explain_dag(spec=getattr(args, "spec", None))
    elif action == "descend":
        query = getattr(args, "query", None)
        if query is None:
            query = "architecture invariants"
        result = descend_context(query=str(query), path=getattr(args, "path", None))
    elif action == "race":
        timeout_raw = getattr(args, "timeout", None)
        timeout_s = 5.0 if timeout_raw is None else float(timeout_raw)
        result = run_race(spec=getattr(args, "spec", None), timeout_s=timeout_s)
    elif action == "list":
        result = list_depot_packs(
            store_dir=getattr(args, "store_dir", None),
            pattern=getattr(args, "pattern", None),
        )
    elif action == "run":
        pack_id = getattr(args, "pack_id", None) or getattr(args, "pack", None)
        if not pack_id:
            err = {"ok": False, "error_type": "ValueError", "message": "Missing pack_id (positional or --pack)."}
            print(json.dumps(err, indent=2, sort_keys=True) if as_json else err["message"])
            return 1
        try:
            inputs = _parse_kv_inputs(getattr(args, "input", None))
        except ValueError as exc:
            err = {"ok": False, "error_type": "ValueError", "message": str(exc)}
            print(json.dumps(err, indent=2, sort_keys=True) if as_json else err["message"])
            return 1
        dry_run = bool(getattr(args, "dry_run", False))
        store_dir = getattr(args, "store_dir", None)
        if str(pack_id).strip().startswith("depot://") and store_dir is None:
            from fractalpus.do_router import dispatch_do

            result = dispatch_do(str(pack_id).strip(), dry_run=dry_run, stack_context=inputs or None)
            rc = 0 if result.get("status") == "ok" else 1
        else:
            result = run_depot_pack(
                str(pack_id),
                inputs or None,
                dry_run=dry_run,
                store_dir=store_dir,
            )
            rc = 0 if result.get("ok", True) else 1
    elif action == "verify":
        target = getattr(args, "target_pos", None) or getattr(args, "target", None)
        if not target:
            err = {"ok": False, "error_type": "ValueError", "message": "Missing target (positional or --target)."}
            print(json.dumps(err, indent=2, sort_keys=True) if as_json else err["message"])
            return 1
        result = verify_depot_pack(target)
        rc = 0 if result.get("ok", True) else 1
    else:
        result = probe_depot_capabilities()
        action = "status"

    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
    else:
        print(_format_human(action, result))
    return rc


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_depot = subparsers.add_parser(
        "depot",
        help="Inspect, list, run, and verify Smartscript-Depot packs via the canonical bridge.",
    )
    p_depot.add_argument("--json", action="store_true", default=False, help="Output JSON.")
    p_depot.set_defaults(func=cmd_depot, depot_command="status")

    depot_sub = p_depot.add_subparsers(dest="depot_command")

    p_status = depot_sub.add_parser(
        "status",
        help="Probe Smartscript-Depot installation status and capabilities.",
    )
    p_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_status.set_defaults(func=cmd_depot, depot_command="status")

    p_list = depot_sub.add_parser(
        "list",
        help="List available depot and SmartScript packs.",
    )
    p_list.add_argument("--store-dir", default=None, help="Optional local pack store directory.")
    p_list.add_argument("--pattern", default=None, help="Optional substring or glob pattern filter.")
    p_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_list.set_defaults(func=cmd_depot, depot_command="list")

    p_run = depot_sub.add_parser(
        "run",
        help="Run a depot pack or depot:// URI via the unified router.",
    )
    p_run.add_argument("pack_id", nargs="?", default=None, help="Pack identifier or depot:// URI.")
    p_run.add_argument("--pack", default=None, help="Pack identifier or depot:// URI (alternative to positional).")
    p_run.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="K=V",
        help="Repeatable key=value input parameter.",
    )
    p_run.add_argument("--dry-run", action="store_true", default=False, help="Simulate without side effects.")
    p_run.add_argument("--store-dir", default=None, help="Optional local pack store directory.")
    p_run.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_run.set_defaults(func=cmd_depot, depot_command="run")

    p_verify = depot_sub.add_parser(
        "verify",
        help="Verify a depot pack or manifest certificate.",
    )
    p_verify.add_argument("target_pos", metavar="target", nargs="?", default=None, help="Pack ID or manifest path.")
    p_verify.add_argument("--target", default=None, help="Pack ID or manifest path (alternative to positional).")
    p_verify.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_verify.set_defaults(func=cmd_depot, depot_command="verify")

    p_explain = depot_sub.add_parser(
        "explain",
        help="Explain a DAG specification via ssdepot.",
    )
    p_explain.add_argument("--spec", default=None, help="Path, JSON string, or URI describing the DAG.")
    p_explain.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_explain.set_defaults(func=cmd_depot, depot_command="explain")

    p_descend = depot_sub.add_parser(
        "descend",
        help="Descend repository context via ssdepot.",
    )
    p_descend.add_argument(
        "--query",
        default="architecture invariants",
        help="Context descent query (default: 'architecture invariants').",
    )
    p_descend.add_argument("--path", default=None, help="Target directory path.")
    p_descend.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_descend.set_defaults(func=cmd_depot, depot_command="descend")

    p_race = depot_sub.add_parser(
        "race",
        help="Run a speculative race via ssdepot.",
    )
    p_race.add_argument("--spec", default=None, help="Path or JSON string describing the race spec.")
    p_race.add_argument("--timeout", type=float, default=5.0, help="Race timeout in seconds (default: 5.0).")
    p_race.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_race.set_defaults(func=cmd_depot, depot_command="race")

    p_pkg = depot_sub.add_parser(
        "package-contribution",
        help="Build and emit a consent-gated local PR bundle for SmartScript contribution.",
    )
    p_pkg.add_argument("--manifest", required=True, help="Path to contribution manifest JSON.")
    p_pkg.add_argument("--output-dir", required=True, help="Directory to write the local PR bundle.")
    p_pkg.add_argument(
        "--consent-receipt",
        default=None,
        help="Path to verbatim human-typed consent receipt JSON.",
    )
    p_pkg.add_argument(
        "--private-denylist",
        default=None,
        help="Optional path to private-repo denylist file or comma-separated terms.",
    )
    p_pkg.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_pkg.set_defaults(func=cmd_depot, depot_command="package-contribution")

    return p_depot


COMMAND_SPEC = CommandSpec(
    name="depot",
    help="Inspect, list, run, and verify Smartscript-Depot packs via the canonical bridge.",
    register_parser=register_parser,
    handler=cmd_depot,
    group="lab",
)
