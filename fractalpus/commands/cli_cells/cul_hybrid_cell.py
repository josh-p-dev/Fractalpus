"""Self-registering CLI cell for ``fractalpus ghost-hands hybrid``."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fractalpus.cul.hybrid_session import (
    HybridHandoffError,
    HybridSessionError,
    HybridSessionManager,
    detect_desktop_backend,
    validate_receipt_dict,
)

_BACKEND_CHOICES: tuple[str, ...] = (
    "hdesk",
    "xvfb",
    "macos_spaces",
    "isolated_virtual",
)


def _emit(payload: Any, *, as_json: bool, text_lines: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        for line in text_lines:
            print(line)


def _receipt_summary_lines(receipt: Any, *, label: str) -> list[str]:
    teardown = getattr(receipt, "teardown", None)
    leaked = getattr(teardown, "leaked_resources", 0) if teardown is not None else 0
    return [
        f"{label}: {'OK' if receipt.ok else 'FAIL'}",
        f"session_id={getattr(receipt, 'session_id', 'unknown')} backend={getattr(receipt, 'backend', 'unknown')}",
        f"focus_stolen={getattr(receipt, 'focus_stolen', 0)} leaked_resources={leaked}",
    ]


def cmd_cul_hybrid(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    subcmd = str(getattr(args, "cul_hybrid_command", ""))

    try:
        manager = HybridSessionManager()

        if subcmd == "status":
            status_data = manager.status()
            detected_backend = detect_desktop_backend()
            payload: dict[str, Any] = {
                "ok": True,
                "detected_backend": detected_backend,
                "status": status_data,
            }
            lines = [
                f"detected_backend={detected_backend}",
                f"status={json.dumps(status_data, sort_keys=True, default=str)}",
            ]
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0

        if subcmd == "demo":
            receipt = manager.run_demo_lifecycle(backend=getattr(args, "backend", None))
            payload = receipt.to_dict()
            lines = _receipt_summary_lines(receipt, label="cul-hybrid demo")
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0 if receipt.ok else 1

        if subcmd == "verify":
            receipt = manager.run_demo_lifecycle(backend=getattr(args, "backend", None))
            validated = validate_receipt_dict(receipt.to_dict())
            passed = bool(
                validated.ok
                and validated.focus_stolen == 0
                and validated.teardown.leaked_resources == 0
            )
            payload = validated.to_dict()
            lines = _receipt_summary_lines(
                validated,
                label=f"cul-hybrid verify ({'PASS' if passed else 'FAIL'})",
            )
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0 if passed else 1

        return 2
    except (HybridSessionError, HybridHandoffError, ValueError) as exc:
        err_payload = {
            "ok": False,
            "command": f"cul-hybrid {subcmd}".strip(),
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if as_json:
            print(json.dumps(err_payload, indent=2, sort_keys=True))
        else:
            sys.stderr.write(
                f"error (cul-hybrid {subcmd}): {type(exc).__name__}: {exc}\n"
            )
        return 1


def _add_backend_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--backend",
        choices=_BACKEND_CHOICES,
        default=None,
        help="Override desktop isolation backend.",
    )


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")


def register_parser(
    subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None
) -> None:
    """Register ``fractalpus ghost-hands hybrid`` subparser."""
    skip = set(skip_cmds or ())
    if "cul-hybrid" in skip:
        return

    p_ch = subparsers.add_parser(
        "cul-hybrid",
        help="Inspect, demo, and verify Ghost Hands hybrid desktop isolation sessions.",
    )
    ch_sub = p_ch.add_subparsers(dest="cul_hybrid_command", required=True)

    p_status = ch_sub.add_parser(
        "status", help="Show hybrid session manager status and detected desktop backend."
    )
    _add_json_flag(p_status)
    p_status.set_defaults(func=cmd_cul_hybrid)

    p_demo = ch_sub.add_parser(
        "demo", help="Run a demo hybrid session lifecycle and emit its receipt."
    )
    _add_backend_flag(p_demo)
    _add_json_flag(p_demo)
    p_demo.set_defaults(func=cmd_cul_hybrid)

    p_verify = ch_sub.add_parser(
        "verify",
        help="Run and validate a hybrid session lifecycle for zero focus theft and zero leaks.",
    )
    _add_backend_flag(p_verify)
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_cul_hybrid)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_cul_hybrid",
    "register_parser",
)
