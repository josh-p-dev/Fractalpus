"""Drop-in CLI command cell: ``fractalpus gh-primitives``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.primitives.dialog_handler import (
    DialogFieldInput,
    handle_dialog,
)
from fractalpus.ghost_hands.primitives.drag_drop_canvas import (
    CanvasPoint,
    drag_on_canvas,
)
from fractalpus.ghost_hands.primitives.menu_navigator import navigate_menu
from fractalpus.ghost_hands.primitives.shortcut_chord_palette import (
    invoke_command_palette,
    invoke_shortcut_chord,
)


def _parse_xy_arg(raw: str) -> tuple[int, int]:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 2:
        raise argparse.ArgumentTypeError(f"Invalid coordinate '{raw}': expected 'X,Y'")
    try:
        return (int(parts[0]), int(parts[1]))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid coordinate '{raw}': X and Y must be integers"
        ) from exc


def _parse_field_arg(raw: str) -> DialogFieldInput:
    if "=" not in raw:
        raise argparse.ArgumentTypeError(
            f"Invalid field '{raw}': expected 'LABEL=VALUE'"
        )
    label, value = raw.split("=", 1)
    label = label.strip()
    if not label:
        raise argparse.ArgumentTypeError(f"Invalid field '{raw}': LABEL cannot be empty")
    return DialogFieldInput(label=label, value=value)


def _expand_menu_path(raw_paths: list[str]) -> list[str]:
    steps: list[str] = []
    for entry in raw_paths:
        for part in entry.split(">"):
            cleaned = part.strip()
            if cleaned:
                steps.append(cleaned)
    return steps


def _read_optional_frame(path_str: str | None) -> bytes | None:
    if not path_str:
        return None
    p = Path(path_str).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"Frame file not found: {p}")
    return p.read_bytes()


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-primitives",
        help="Invoke vision-motor Ghost Hands GUI primitives with Canon Law 1 purity verification.",
    )
    parser.add_argument(
        "--primitive",
        required=True,
        choices=("menu", "dialog", "drag", "chord", "palette"),
        help="Vision-motor primitive to execute.",
    )
    parser.add_argument("--backend", default=None, help="Hardware input backend override.")
    parser.add_argument("--os", dest="os_name", default=None, help="Target OS name override.")
    parser.add_argument("--pre-frame", default=None, help="Path to pre-action frame capture file.")
    parser.add_argument("--post-frame", default=None, help="Path to post-action frame capture file.")

    # menu options
    parser.add_argument(
        "--menu-path",
        action="append",
        default=[],
        help="Menu path segment or '>' separated path (e.g. 'File>Export>PNG'). Repeatable.",
    )
    parser.add_argument(
        "--context-xy",
        type=_parse_xy_arg,
        default=None,
        metavar="X,Y",
        help="Optional context-click coordinates before navigating the menu.",
    )
    parser.add_argument(
        "--keyboard-arrows",
        action="store_true",
        help="Use keyboard arrow navigation for menu traversal.",
    )

    # dialog options
    parser.add_argument("--dialog-kind", default="modal", help="Dialog kind label (default: modal).")
    parser.add_argument(
        "--field",
        action="append",
        type=_parse_field_arg,
        default=[],
        metavar="LABEL=VALUE",
        help="Dialog field input to fill (repeatable).",
    )
    parser.add_argument("--confirm", default="OK", help="Confirm button label (default: OK).")
    parser.add_argument("--dismiss", action="store_true", help="Dismiss the dialog instead of confirming.")

    # drag options
    parser.add_argument("--start", type=_parse_xy_arg, default=None, metavar="X,Y", help="Drag start X,Y.")
    parser.add_argument("--end", type=_parse_xy_arg, default=None, metavar="X,Y", help="Drag end X,Y.")
    parser.add_argument("--steps", type=int, default=8, help="Interpolation steps for drag (default: 8).")
    parser.add_argument("--gesture-kind", default="drag_drop", help="Gesture kind label (default: drag_drop).")
    parser.add_argument(
        "--modifier",
        action="append",
        default=[],
        help="Modifier key held during drag (repeatable).",
    )

    # chord options
    parser.add_argument("--chord", default=None, help="Shortcut chord or semantic action name.")

    # palette options
    parser.add_argument("--query", default=None, help="Command palette query string.")
    parser.add_argument(
        "--palette-action",
        default="command_palette",
        help="Semantic action that opens the command palette (default: command_palette).",
    )

    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    parser.set_defaults(func=cmd_gh_primitives)
    return parser


def cmd_gh_primitives(args: argparse.Namespace) -> int:
    try:
        pre_frame = _read_optional_frame(args.pre_frame)
        post_frame = _read_optional_frame(args.post_frame)
    except FileNotFoundError as exc:
        err = {"ok": False, "error": str(exc)}
        if args.json:
            print(json.dumps(err, indent=2))
        else:
            print(f"error: {err['error']}", file=sys.stderr)
        return 1

    common = {
        "backend": args.backend,
        "os_name": args.os_name,
        "pre_frame": pre_frame,
        "post_frame": post_frame,
    }

    prim = args.primitive
    if prim == "menu":
        menu_path = _expand_menu_path(list(args.menu_path or ()))
        result = navigate_menu(
            menu_path,
            context_click_xy=args.context_xy,
            use_keyboard_arrows=bool(args.keyboard_arrows),
            **common,
        )
    elif prim == "dialog":
        result = handle_dialog(
            dialog_kind=args.dialog_kind,
            fields=tuple(args.field or ()),
            confirm_button=args.confirm,
            dismiss=bool(args.dismiss),
            **common,
        )
    elif prim == "drag":
        if args.start is None or args.end is None:
            err = {"ok": False, "error": "--start and --end are required for --primitive drag"}
            if args.json:
                print(json.dumps(err, indent=2))
            else:
                print(f"error: {err['error']}", file=sys.stderr)
            return 1
        result = drag_on_canvas(
            CanvasPoint(*args.start),
            CanvasPoint(*args.end),
            gesture_kind=args.gesture_kind,
            steps=args.steps,
            modifiers=tuple(args.modifier or ()),
            **common,
        )
    elif prim == "chord":
        if not args.chord:
            err = {"ok": False, "error": "--chord is required for --primitive chord"}
            if args.json:
                print(json.dumps(err, indent=2))
            else:
                print(f"error: {err['error']}", file=sys.stderr)
            return 1
        result = invoke_shortcut_chord(args.chord, **common)
    elif prim == "palette":
        if args.query is None:
            err = {"ok": False, "error": "--query is required for --primitive palette"}
            if args.json:
                print(json.dumps(err, indent=2))
            else:
                print(f"error: {err['error']}", file=sys.stderr)
            return 1
        result = invoke_command_palette(
            args.query,
            palette_action=args.palette_action,
            **common,
        )
    else:
        err = {"ok": False, "error": f"Unknown primitive: {prim}"}
        if args.json:
            print(json.dumps(err, indent=2))
        else:
            print(f"error: {err['error']}", file=sys.stderr)
        return 1

    payload = result.to_dict()
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"primitive={prim} ok={result.ok} exit_code={result.exit_code} "
            f"vision_model={result.vision_model} changed={result.frame_delta.changed}"
        )
    return int(result.exit_code)


COMMAND_SPEC = CommandSpec(
    name="gh-primitives",
    help="Execute vision-motor Ghost Hands GUI primitives with Canon Law 1 purity checks.",
    register_parser=register_parser,
    handler=cmd_gh_primitives,
    group="ghost-hands",
)
