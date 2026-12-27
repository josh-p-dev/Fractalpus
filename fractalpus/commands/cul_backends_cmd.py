"""Drop-in CLI command cell: ``fractalpus cul-backends``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.cul.backends import (
    detect_platform,
    emit_backend_decision_event,
    get_platform_backend,
    probe_all_backends,
    self_test_all_backends,
)

ORGAN_ID = "fractalpus.commands.cul_backends_cmd"
_SINGLE_PLATFORMS: tuple[str, ...] = ("auto", "windows", "linux", "macos")
_MULTI_PLATFORMS: tuple[str, ...] = ("auto", "windows", "linux", "macos", "all")


def _resolve_platform(raw_platform: str | None) -> str:
    value = (raw_platform or "auto").strip().lower()
    if value == "auto":
        return detect_platform()
    return value


def _receipt_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _emit_output(payload: dict[str, Any], *, as_json: bool, lines: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
        return
    for line in lines:
        print(line)


def _format_report_line(platform: str, report: dict[str, Any]) -> str:
    return (
        f"[{platform}] backend={report.get('backend_name')} "
        f"session={report.get('session_type')} display={report.get('display_server')} "
        f"available={report.get('available')} ax={report.get('accessibility_available')} "
        f"capture={report.get('capture_available')} actuate={report.get('actuation_available')} "
        f"isolated={report.get('isolated_session_available')}"
    )


def _handle_probe(args: argparse.Namespace, *, as_json: bool) -> int:
    raw_platform = str(getattr(args, "platform", "auto") or "auto")
    resolved = _resolve_platform(raw_platform)
    backend = get_platform_backend(platform_override=resolved)
    report = backend.probe_capabilities()
    report_dict = report.to_dict()

    contract, effect = emit_backend_decision_event(
        action="cli_probe",
        consumer_id=ORGAN_ID,
        activation_mechanism="cli:cul-backends:probe",
        before=f"requested={raw_platform}",
        after=f"platform={resolved},available={report.available}",
        receipt_id=_receipt_id("cul-backends-probe"),
        organ_id=ORGAN_ID,
        effective=bool(report.available),
        provenance="live_execution" if report.available else "dry_run",
        detail={
            "command": "probe",
            "platform": resolved,
            "backend_name": report.backend_name,
            "available": report.available,
        },
    )

    payload: dict[str, Any] = {
        "ok": True,
        "command": "probe",
        "platform": resolved,
        "report": report_dict,
        "decision_contract": contract,
        "decision_effect": effect,
    }
    _emit_output(payload, as_json=as_json, lines=[_format_report_line(resolved, report_dict)])
    return 0


def _handle_capabilities(args: argparse.Namespace, *, as_json: bool) -> int:
    raw_platform = str(getattr(args, "platform", "auto") or "auto").strip().lower()
    if raw_platform == "all":
        all_reports = probe_all_backends()
        capabilities = {key: val.to_dict() for key, val in all_reports.items()}
        selected = "all"
    else:
        resolved = _resolve_platform(raw_platform)
        backend = get_platform_backend(platform_override=resolved)
        capabilities = {resolved: backend.probe_capabilities().to_dict()}
        selected = resolved

    any_avail = any(bool(item.get("available")) for item in capabilities.values())
    contract, effect = emit_backend_decision_event(
        action="cli_capabilities",
        consumer_id=ORGAN_ID,
        activation_mechanism="cli:cul-backends:capabilities",
        before=f"requested={raw_platform}",
        after=f"platforms={','.join(sorted(capabilities))},any_available={any_avail}",
        receipt_id=_receipt_id("cul-backends-capabilities"),
        organ_id=ORGAN_ID,
        effective=any_avail,
        provenance="live_execution" if any_avail else "dry_run",
        detail={
            "command": "capabilities",
            "platform": selected,
            "platforms_probed": sorted(capabilities),
            "any_available": any_avail,
        },
    )

    payload: dict[str, Any] = {
        "ok": True,
        "command": "capabilities",
        "platform": selected,
        "capabilities": capabilities,
        "decision_contract": contract,
        "decision_effect": effect,
    }
    lines = [_format_report_line(key, val) for key, val in capabilities.items()]
    _emit_output(payload, as_json=as_json, lines=lines)
    return 0


def _handle_self_test(args: argparse.Namespace, *, as_json: bool) -> int:
    raw_platform = str(getattr(args, "platform", "auto") or "auto").strip().lower()
    if raw_platform == "all":
        raw_results = self_test_all_backends()
        results = {key: val.to_dict() for key, val in raw_results.items()}
        selected = "all"
    else:
        resolved = _resolve_platform(raw_platform)
        backend = get_platform_backend(platform_override=resolved)
        res = backend.self_test()
        results = {resolved: res.to_dict()}
        selected = resolved

    all_ok = bool(results) and all(bool(item.get("ok")) for item in results.values())
    all_avail = bool(results) and all(
        bool((item.get("capability_report") or {}).get("available")) for item in results.values()
    )

    contract, effect = emit_backend_decision_event(
        action="cli_self_test",
        consumer_id=ORGAN_ID,
        activation_mechanism="cli:cul-backends:self-test",
        before=f"requested={raw_platform}",
        after=f"platform={selected},ok={all_ok},all_available={all_avail}",
        receipt_id=_receipt_id("cul-backends-self-test"),
        organ_id=ORGAN_ID,
        effective=(all_ok and all_avail),
        provenance="live_execution" if (all_ok and all_avail) else "dry_run",
        detail={
            "command": "self-test",
            "platform": selected,
            "ok": all_ok,
            "all_available": all_avail,
            "platforms_tested": sorted(results),
        },
    )

    payload: dict[str, Any] = {
        "ok": all_ok,
        "command": "self-test",
        "platform": selected,
        "results": results,
        "decision_contract": contract,
        "decision_effect": effect,
    }
    lines = [
        f"[{key}] ok={val.get('ok')} backend={val.get('backend_name')} "
        f"errors={list(val.get('errors') or ())}"
        for key, val in results.items()
    ]
    _emit_output(payload, as_json=as_json, lines=lines)
    return 0 if all_ok else 1


def _add_common_subparser_args(parser: argparse.ArgumentParser, choices: tuple[str, ...], help_text: str) -> None:
    parser.add_argument("--platform", choices=choices, default="auto", help=help_text)
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON output.",
    )


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "cul-backends",
        help="Probe and self-test cross-platform Ghost Hands native backends (Windows/Linux/macOS).",
    )
    parser.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON output.")
    parser.set_defaults(func=cmd_cul_backends, subcommand="probe", platform="auto")

    nested = parser.add_subparsers(dest="subcommand", required=False)

    probe_p = nested.add_parser("probe", help="Probe native Ghost Hands backend capabilities for a platform.")
    _add_common_subparser_args(probe_p, _SINGLE_PLATFORMS, "Target platform to probe (default: auto).")
    probe_p.set_defaults(func=cmd_cul_backends, subcommand="probe")

    cap_p = nested.add_parser("capabilities", help="Show capability report(s) for one or all platforms.")
    _add_common_subparser_args(cap_p, _MULTI_PLATFORMS, "Target platform or 'all' (default: auto).")
    cap_p.set_defaults(func=cmd_cul_backends, subcommand="capabilities")

    test_p = nested.add_parser("self-test", help="Run non-destructive self-test checks for one or all platforms.")
    _add_common_subparser_args(test_p, _MULTI_PLATFORMS, "Target platform or 'all' (default: auto).")
    test_p.set_defaults(func=cmd_cul_backends, subcommand="self-test")

    return parser


def cmd_cul_backends(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    subcommand = getattr(args, "subcommand", None) or "probe"
    try:
        if subcommand == "probe":
            return _handle_probe(args, as_json=as_json)
        if subcommand == "capabilities":
            return _handle_capabilities(args, as_json=as_json)
        if subcommand == "self-test":
            return _handle_self_test(args, as_json=as_json)
        raise ValueError(f"Unknown cul-backends subcommand: {subcommand}")
    except Exception as exc:
        err = {"ok": False, "command": subcommand, "error": str(exc)}
        if as_json:
            print(json.dumps(err, indent=2))
        else:
            print(f"error: {err['error']}", file=sys.stderr)
        return 1


COMMAND_SPEC = CommandSpec(
    name="cul-backends",
    help="Probe and self-test cross-platform Ghost Hands native backends (Windows/Linux/macOS).",
    register_parser=register_parser,
    handler=cmd_cul_backends,
    group="ghost-hands",
)
