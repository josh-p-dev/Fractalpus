"""Behavioral tests for Ghost Hands vision-motor GUI primitives and CLI cell."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.commands.gh_primitives_cmd import COMMAND_SPEC, cmd_gh_primitives
from fractalpus.ghost_hands import primitives
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.primitives import (
    CanvasPoint,
    DialogFieldInput,
    drag_on_canvas,
    handle_dialog,
    invoke_command_palette,
    invoke_shortcut_chord,
    navigate_menu,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

PRE_FRAME = b"\x89PNG\r\n\x1a\nframe-before-0000"
POST_FRAME = b"\x89PNG\r\n\x1a\nframe-after-1111"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    COMMAND_SPEC.register_parser(sub)
    return parser


def _assert_purity_ok(result: object) -> None:
    assert result.ok is True
    assert result.exit_code == 0
    assert result.purity_verdict.ok is True
    assert result.frame_delta.changed is True
    assert result.vision_model == MODEL_SLUG_JEV_1_16_0
    assert len(result.hardware_input_events) > 0


@pytest.mark.parametrize(
    ("os_name", "backend"),
    [
        ("windows", "sendinput"),
        ("macos", "cgevent"),
        ("linux", "uinput"),
    ],
)
def test_all_primitives_succeed_with_genuine_backends(os_name: str, backend: str) -> None:
    menu_res = navigate_menu(
        ["File", "Export", "PNG"],
        context_click_xy=(120, 80),
        use_keyboard_arrows=True,
        os_name=os_name,
        backend=backend,
        pre_frame=PRE_FRAME,
        post_frame=POST_FRAME,
    )
    _assert_purity_ok(menu_res)
    assert menu_res.menu_path == ("File", "Export", "PNG")
    assert all(ev["backend"] == backend for ev in menu_res.hardware_input_events)

    dialog_res = handle_dialog(
        dialog_kind="save_as",
        fields=(DialogFieldInput(label="Filename", value="report.pdf", xy=(200, 140)),),
        confirm_button="Save",
        os_name=os_name,
        backend=backend,
        pre_frame=PRE_FRAME,
        post_frame=POST_FRAME,
    )
    _assert_purity_ok(dialog_res)
    assert dialog_res.fields_filled == ("Filename",)
    assert all(ev["backend"] == backend for ev in dialog_res.hardware_input_events)

    drag_res = drag_on_canvas(
        CanvasPoint(10, 20),
        CanvasPoint(210, 120),
        gesture_kind="drag_drop",
        steps=4,
        modifiers=("shift",),
        os_name=os_name,
        backend=backend,
        pre_frame=PRE_FRAME,
        post_frame=POST_FRAME,
    )
    _assert_purity_ok(drag_res)
    assert drag_res.start == CanvasPoint(10, 20)
    assert drag_res.end == CanvasPoint(210, 120)
    assert len(drag_res.waypoints) >= 2
    assert all(ev["backend"] == backend for ev in drag_res.hardware_input_events)

    chord_res = invoke_shortcut_chord(
        "save",
        os_name=os_name,
        backend=backend,
        pre_frame=PRE_FRAME,
        post_frame=POST_FRAME,
    )
    _assert_purity_ok(chord_res)
    assert chord_res.requested_chord == "save"
    assert all(ev["backend"] == backend for ev in chord_res.hardware_input_events)

    palette_res = invoke_command_palette(
        "Reload Window",
        os_name=os_name,
        backend=backend,
        pre_frame=PRE_FRAME,
        post_frame=POST_FRAME,
    )
    _assert_purity_ok(palette_res)
    assert palette_res.palette_query == "Reload Window"
    assert all(ev["backend"] == backend for ev in palette_res.hardware_input_events)


@pytest.mark.parametrize("banned_backend", ["mock", "cdp", "wm_settext"])
def test_primitives_fail_closed_on_banned_backend(banned_backend: str) -> None:
    results = [
        navigate_menu(["File", "Open"], backend=banned_backend, pre_frame=PRE_FRAME, post_frame=POST_FRAME),
        handle_dialog(fields=(), backend=banned_backend, pre_frame=PRE_FRAME, post_frame=POST_FRAME),
        drag_on_canvas(
            CanvasPoint(0, 0),
            CanvasPoint(50, 50),
            backend=banned_backend,
            pre_frame=PRE_FRAME,
            post_frame=POST_FRAME,
        ),
        invoke_shortcut_chord("copy", backend=banned_backend, pre_frame=PRE_FRAME, post_frame=POST_FRAME),
        invoke_command_palette("Open File", backend=banned_backend, pre_frame=PRE_FRAME, post_frame=POST_FRAME),
    ]
    for res in results:
        assert res.ok is False
        assert res.exit_code == INPUT_PURITY_EXIT_CODE
        assert res.purity_verdict.ok is False


def test_primitives_fail_closed_on_zero_pixel_delta() -> None:
    results = [
        navigate_menu(["File", "Open"], backend="sendinput", pre_frame=PRE_FRAME, post_frame=PRE_FRAME),
        handle_dialog(fields=(), backend="sendinput", pre_frame=PRE_FRAME, post_frame=PRE_FRAME),
        drag_on_canvas(
            CanvasPoint(0, 0),
            CanvasPoint(50, 50),
            backend="sendinput",
            pre_frame=PRE_FRAME,
            post_frame=PRE_FRAME,
        ),
        invoke_shortcut_chord("copy", backend="sendinput", pre_frame=PRE_FRAME, post_frame=PRE_FRAME),
        invoke_command_palette("Open File", backend="sendinput", pre_frame=PRE_FRAME, post_frame=PRE_FRAME),
    ]
    for res in results:
        assert res.ok is False
        assert res.exit_code == INPUT_PURITY_EXIT_CODE
        assert res.frame_delta.changed is False


@pytest.mark.parametrize(
    "cli_args",
    [
        ["gh-primitives", "--primitive", "menu", "--menu-path", "File>Export>PNG", "--context-xy", "10,20", "--keyboard-arrows"],
        ["gh-primitives", "--primitive", "dialog", "--dialog-kind", "modal", "--field", "Name=Alice", "--confirm", "OK"],
        ["gh-primitives", "--primitive", "drag", "--start", "10,10", "--end", "90,90", "--steps", "4", "--gesture-kind", "drag_drop", "--modifier", "ctrl"],
        ["gh-primitives", "--primitive", "chord", "--chord", "save"],
        ["gh-primitives", "--primitive", "palette", "--query", "Toggle Terminal", "--palette-action", "command_palette"],
    ],
)
def test_cli_primitives_pass_and_fail_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    cli_args: list[str],
) -> None:
    pre_path = tmp_path / "pre.bin"
    post_path = tmp_path / "post.bin"
    pre_path.write_bytes(PRE_FRAME)
    post_path.write_bytes(POST_FRAME)

    parser = _build_parser()
    assert COMMAND_SPEC.name == "gh-primitives"
    assert COMMAND_SPEC.group == "ghost-hands"

    args_ok = parser.parse_args(
        [*cli_args, "--os", "windows", "--backend", "sendinput", "--pre-frame", str(pre_path), "--post-frame", str(post_path), "--json"]
    )
    rc_ok = cmd_gh_primitives(args_ok)
    payload_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert payload_ok["ok"] is True
    assert payload_ok["exit_code"] == 0
    assert payload_ok["vision_model"] == MODEL_SLUG_JEV_1_16_0

    args_fail = parser.parse_args(
        [*cli_args, "--os", "windows", "--backend", "sendinput", "--pre-frame", str(pre_path), "--post-frame", str(pre_path), "--json"]
    )
    rc_fail = cmd_gh_primitives(args_fail)
    payload_fail = json.loads(capsys.readouterr().out)
    assert rc_fail == INPUT_PURITY_EXIT_CODE
    assert payload_fail["ok"] is False
    assert payload_fail["exit_code"] == INPUT_PURITY_EXIT_CODE


def test_primitives_package_exports_existing_and_new_symbols() -> None:
    expected = [
        # Existing
        "open_app",
        "compute_frame_delta",
        "normalize_hotkey",
        # New
        "MenuNavigator",
        "MenuNavigationResult",
        "MenuTarget",
        "navigate_menu",
        "DialogFieldInput",
        "DialogHandler",
        "DialogInteractionResult",
        "handle_dialog",
        "CanvasPoint",
        "DragDropCanvas",
        "DragDropResult",
        "drag_on_canvas",
        "ShortcutChordPalette",
        "ShortcutChordResult",
        "invoke_command_palette",
        "invoke_shortcut_chord",
    ]
    for name in expected:
        assert hasattr(primitives, name), f"Missing export: {name}"
        assert name in primitives.__all__, f"Missing from __all__: {name}"


def test_live_cli_entrypoint_invokes_gh_primitives_end_to_end(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.commands import discover_commands
    from scripts import fractalpus_cli

    discovered = discover_commands()
    assert "gh-primitives" in discovered
    assert discovered["gh-primitives"].group == "ghost-hands"

    pre_path = tmp_path / "pre.bin"
    post_path = tmp_path / "post.bin"
    pre_path.write_bytes(PRE_FRAME)
    post_path.write_bytes(POST_FRAME)

    rc_ok = fractalpus_cli.main(
        [
            "gh-primitives",
            "--primitive",
            "chord",
            "--chord",
            "save",
            "--os",
            "windows",
            "--backend",
            "sendinput",
            "--pre-frame",
            str(pre_path),
            "--post-frame",
            str(post_path),
            "--json",
        ]
    )
    payload_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert payload_ok["ok"] is True
    assert payload_ok["exit_code"] == 0
    assert payload_ok["vision_model"] == MODEL_SLUG_JEV_1_16_0
    assert payload_ok["purity_verdict"]["ok"] is True
    assert payload_ok["frame_delta"]["changed"] is True

    rc_fail = fractalpus_cli.main(
        [
            "gh-primitives",
            "--primitive",
            "chord",
            "--chord",
            "save",
            "--os",
            "windows",
            "--backend",
            "mock",
            "--pre-frame",
            str(pre_path),
            "--post-frame",
            str(post_path),
            "--json",
        ]
    )
    payload_fail = json.loads(capsys.readouterr().out)
    assert rc_fail == INPUT_PURITY_EXIT_CODE
    assert payload_fail["ok"] is False
    assert payload_fail["exit_code"] == INPUT_PURITY_EXIT_CODE
    assert payload_fail["purity_verdict"]["ok"] is False
