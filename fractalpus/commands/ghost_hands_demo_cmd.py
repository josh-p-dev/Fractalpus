"""Cellular CLI command: ``fractalpus ghost-hands demo`` / ``fractalpus hands demo``.

Wires the hybrid browser + native desktop Ghost Hands proof-bundle demo
subcommand onto ``hands`` and ``ghost-hands`` without modifying ``hands_cmd.py``
or ``fractalpus/commands/__init__.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import fractalpus.commands as _commands
import fractalpus.commands.hands_cmd as _hands_cmd
from fractalpus.commands import CommandSpec

_WRAP_SENTINEL = "_ghost_hands_demo_wrapped"


def register_demo_subparser(
    subparsers: argparse._SubParsersAction[Any],
) -> argparse.ArgumentParser:
    """Register the ``demo`` subcommand on a ``hands`` / ``ghost-hands`` parser."""
    p_demo = subparsers.add_parser(
        "demo",
        help="Run the hybrid browser + native desktop Ghost Hands proof-bundle demo",
    )
    p_demo.add_argument(
        "--goal",
        default="",
        help="Optional end-user goal string for universal Ghost Hands orchestration",
    )
    p_demo.add_argument(
        "--proof-bundle",
        action="store_true",
        help="Emit watchable local proof bundle under .ops/captures/",
    )
    p_demo.add_argument(
        "--output-dir",
        default=None,
        help="Optional proof bundle directory strictly inside .ops/captures/",
    )
    p_demo.add_argument(
        "--repo",
        default=".",
        help="Repository root path",
    )
    p_demo.add_argument(
        "--capture-timeout",
        type=float,
        default=5.5,
        help="Bounded per-HWND capture timeout in seconds",
    )
    p_demo.add_argument(
        "--no-jev",
        action="store_true",
        help="Skip optional hosted Jev visual verification check",
    )
    p_demo.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON receipt",
    )
    p_demo.set_defaults(func=cmd_hands_demo)
    return p_demo


def _format_demo_summary(receipt: dict[str, Any]) -> str:
    """Format a concise human-readable summary from a hybrid demo receipt."""
    status = receipt.get("status", "unknown")
    bundle_dir = receipt.get("bundle_dir") or receipt.get("output_dir") or ""
    live_verified = receipt.get("live_verified") is True
    browser_hwnd = receipt.get("browser_hwnd") or (
        (receipt.get("browser") or {}).get("hwnd")
        if isinstance(receipt.get("browser"), dict)
        else ""
    )
    desktop_hwnd = receipt.get("desktop_hwnd") or (
        (receipt.get("desktop") or {}).get("hwnd")
        if isinstance(receipt.get("desktop"), dict)
        else ""
    )
    browser_delta = receipt.get("browser_interior_pixel_delta")
    if browser_delta is None and isinstance(receipt.get("browser"), dict):
        browser_delta = receipt["browser"].get("interior_delta") or receipt["browser"].get("interior_pixel_delta")
    desktop_delta = receipt.get("desktop_interior_pixel_delta")
    if desktop_delta is None and isinstance(receipt.get("desktop"), dict):
        desktop_delta = receipt["desktop"].get("interior_delta") or receipt["desktop"].get("interior_pixel_delta")
    smartscript_path = receipt.get("smartscript_path") or ""
    html_viewer_path = receipt.get("html_viewer_path") or ""

    lines = [
        f"status: {status}",
        f"live_verified: {live_verified}",
        f"bundle_dir: {bundle_dir}",
        f"browser_hwnd: {browser_hwnd}",
        f"desktop_hwnd: {desktop_hwnd}",
        f"browser_interior_pixel_delta: {browser_delta}",
        f"desktop_interior_pixel_delta: {desktop_delta}",
        f"smartscript_path: {smartscript_path}",
        f"html_viewer_path: {html_viewer_path}",
    ]
    return "\n".join(lines)


def cmd_hands_demo(args: argparse.Namespace) -> int:
    """Execute the hybrid browser + native desktop Ghost Hands demo."""
    as_json = bool(getattr(args, "json", False))
    try:
        from dataclasses import fields as _dc_fields

        from fractalpus.ghost_hands.crucibles.hybrid_browser_desktop_demo import (
            HybridDemoConfig,
            run_hybrid_browser_desktop_demo,
        )

        raw_output_dir = getattr(args, "output_dir", None)
        cfg_kwargs: dict[str, Any] = {
            "repo_root": Path(getattr(args, "repo", ".")).resolve(),
            "output_dir": Path(raw_output_dir) if raw_output_dir else None,
            "capture_timeout_sec": float(getattr(args, "capture_timeout", 5.5)),
            "run_jev_check": not bool(getattr(args, "no_jev", False)),
        }
        if any(f.name == "goal" for f in _dc_fields(HybridDemoConfig)):
            cfg_kwargs["goal"] = str(getattr(args, "goal", "") or "")
        cfg = HybridDemoConfig(**cfg_kwargs)
        receipt = run_hybrid_browser_desktop_demo(cfg)
        if not isinstance(receipt, dict):
            raise TypeError(
                f"Expected dict receipt from run_hybrid_browser_desktop_demo, got {type(receipt).__name__}"
            )
        if as_json:
            print(json.dumps(receipt, indent=2))
        else:
            print(_format_demo_summary(receipt))
        return 0 if receipt.get("live_verified") is True else 1
    except Exception as exc:  # noqa: BLE001 — fail-closed CLI boundary
        err = {"ok": False, "command": "demo", "live_verified": False, "error": str(exc)}
        if as_json:
            print(json.dumps(err, indent=2))
        else:
            print(f"error: {err['error']}", file=sys.stderr)
        return 1


def _find_subparsers_action(
    parser: argparse.ArgumentParser | None,
) -> argparse._SubParsersAction[Any] | None:
    if parser is None or parser._subparsers is None:
        return None
    for action in parser._subparsers._group_actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def _install_demo_subparser_hook() -> None:
    """Idempotently wrap ``hands_cmd._register_hands_subparser`` to add ``demo``."""
    orig = getattr(_hands_cmd, "_register_hands_subparser", None)
    if orig is None or getattr(orig, _WRAP_SENTINEL, False):
        return

    def _wrapped_register_hands_subparser(
        subparsers: argparse._SubParsersAction[Any],
        command_name: str = "hands",
    ) -> Any:
        result = orig(subparsers, command_name=command_name)
        p_hands = result if isinstance(result, argparse.ArgumentParser) else None
        if p_hands is None and hasattr(subparsers, "choices"):
            cand = subparsers.choices.get(command_name)
            if isinstance(cand, argparse.ArgumentParser):
                p_hands = cand
        hands_sub = _find_subparsers_action(p_hands)
        if hands_sub is not None and "demo" not in getattr(hands_sub, "choices", {}):
            register_demo_subparser(hands_sub)
        return result

    setattr(_wrapped_register_hands_subparser, _WRAP_SENTINEL, True)
    _hands_cmd._register_hands_subparser = _wrapped_register_hands_subparser

    def _wrapped_ghost_hands_alias_subparser(
        subparsers: argparse._SubParsersAction[Any],
    ) -> Any:
        return _wrapped_register_hands_subparser(subparsers, command_name="ghost-hands")

    setattr(_wrapped_ghost_hands_alias_subparser, _WRAP_SENTINEL, True)
    _hands_cmd._register_ghost_hands_alias_subparser = _wrapped_ghost_hands_alias_subparser

    # Update module-level COMMAND_SPEC on hands_cmd so subsequent discovery of
    # hands_cmd.py (which sorts alphabetically after ghost_hands_demo_cmd.py)
    # preserves the wrapped register_parser.
    hands_spec = getattr(_hands_cmd, "COMMAND_SPEC", None)
    if isinstance(hands_spec, CommandSpec):
        _hands_cmd.COMMAND_SPEC = replace(
            hands_spec,
            register_parser=_wrapped_register_hands_subparser,
        )

    # Update already-registered CommandSpecs in the central command registry.
    registry = getattr(_commands, "_REGISTRY", {})
    for cmd_name, wrapper in (
        ("hands", _wrapped_register_hands_subparser),
        ("ghost-hands", _wrapped_ghost_hands_alias_subparser),
    ):
        existing = registry.get(cmd_name)
        if isinstance(existing, CommandSpec):
            _commands.register_command(replace(existing, register_parser=wrapper))


_install_demo_subparser_hook()

COMMAND_SPEC = CommandSpec(
    name="ghost-hands-demo",
    help="Internal cellular hook registering 'demo' on 'hands' and 'ghost-hands'.",
    register_parser=None,
    handler=cmd_hands_demo,
    group="ghost-hands",
)

__all__ = [
    "COMMAND_SPEC",
    "cmd_hands_demo",
    "register_demo_subparser",
]
