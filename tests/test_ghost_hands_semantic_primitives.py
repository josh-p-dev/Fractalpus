"""Behavioral end-to-end tests for Ghost Hands OS-Agnostic Semantic GUI Primitives (#4488)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

import fractalpus.ghost_hands as gh_pkg
from fractalpus.ghost_hands import (
    GhostHands,
    KillSwitchError,
    PrimitiveReceipt,
    PrimitiveTierGuard,
    SemanticPrimitiveLibrary,
    TierPolicy,
    encode_png_rgb,
    normalize_hotkey,
    normalize_os_name,
    resolve_accelerator,
)
from fractalpus.ghost_hands.primitives import (
    GhostHandsPrimitiveAdapter,
    compute_frame_delta,
    invoke_menu_command,
    open_app,
    submit_form_field,
    wait_visual_stable,
)


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    r, g, b = rgb
    raw = bytes([r, g, b]) * (width * height)
    return encode_png_rgb(width, height, raw)


@dataclass
class StatefulDesktopTarget:
    """Real stateful in-process multi-window UI target with PNG framebuffer rendering."""

    windows: dict[str, dict[str, Any]] = field(default_factory=dict)
    active_window: str = ""
    tabs: list[str] = field(default_factory=lambda: ["Overview", "Budget", "Notes"])
    active_tab: str = "Overview"
    cells: dict[str, str] = field(default_factory=lambda: {"A1": "100", "B2": "draft"})
    submitted_forms: list[tuple[str, str, str | None]] = field(default_factory=list)
    invoked_commands: list[dict[str, Any]] = field(default_factory=list)
    drag_transfers: list[dict[str, Any]] = field(default_factory=list)
    actuator_calls: int = 0
    _frame_version: int = 0
    _frame_sequence: list[bytes] = field(default_factory=list)

    def _bump_frame(self) -> None:
        self._frame_version += 1

    def render_frame(self) -> bytes:
        if self._frame_sequence:
            if len(self._frame_sequence) > 1:
                return self._frame_sequence.pop(0)
            return self._frame_sequence[0]
        v = (self._frame_version * 37) % 255
        return _solid_png(8, 8, (v, (v * 2) % 255, (v * 3) % 255))

    def snapshot_state(self) -> dict[str, Any]:
        return {
            "active_window": self.active_window,
            "windows": sorted(self.windows.keys()),
            "active_tab": self.active_tab,
            "cells": dict(self.cells),
            "submitted_count": len(self.submitted_forms),
            "invoked_count": len(self.invoked_commands),
            "drag_count": len(self.drag_transfers),
        }

    def as_adapter(self) -> GhostHandsPrimitiveAdapter:
        def _launch(
            app: str,
            *,
            args: Sequence[str] | None = None,
            window_title: str | None = None,
        ) -> dict[str, Any]:
            self.actuator_calls += 1
            title = window_title or app
            self.windows[title] = {"app": app, "args": list(args or ()), "items": ["item-1"]}
            self.active_window = title
            self._bump_frame()
            return {"ok": True, "window": title, "grounding_source": "os_launcher"}

        def _switch_tab(target: str | int, *, hotkey: str | None = None) -> dict[str, Any]:
            self.actuator_calls += 1
            if str(target).lower() == "next":
                idx = (self.tabs.index(self.active_tab) + 1) % len(self.tabs)
                self.active_tab = self.tabs[idx]
            elif isinstance(target, int):
                self.active_tab = self.tabs[(target - 1) % len(self.tabs)]
            else:
                if target not in self.tabs:
                    self.tabs.append(str(target))
                self.active_tab = str(target)
            self._bump_frame()
            return {
                "ok": True,
                "active_tab": self.active_tab,
                "hotkey_used": hotkey,
                "grounding_source": "hotkey" if hotkey else "a11y",
            }

        def _edit_cell(
            cell: str,
            value: str,
            *,
            select_all_hotkey: str,
            clear_first: bool = True,
            commit: bool = True,
        ) -> dict[str, Any]:
            self.actuator_calls += 1
            prev = self.cells.get(cell, "")
            self.cells[cell] = value if clear_first else f"{prev}{value}"
            self._bump_frame()
            return {
                "ok": True,
                "cell": cell,
                "previous_value": prev,
                "new_value": self.cells[cell],
                "select_all_hotkey": select_all_hotkey,
                "committed": commit,
                "grounding_source": "a11y",
            }

        def _drag(
            source_window: str,
            source_target: str,
            dest_window: str,
            dest_target: str,
            *,
            payload: Any = None,
        ) -> dict[str, Any]:
            self.actuator_calls += 1
            self.windows.setdefault(source_window, {"items": []})
            self.windows.setdefault(dest_window, {"items": []})
            self.windows[dest_window].setdefault("items", []).append(
                payload if payload is not None else source_target
            )
            self.drag_transfers.append(
                {
                    "from": f"{source_window}:{source_target}",
                    "to": f"{dest_window}:{dest_target}",
                    "payload": payload,
                }
            )
            self._bump_frame()
            return {"ok": True, "grounding_source": "hybrid"}

        def _submit(
            field_name: str,
            value: str,
            *,
            submit_button: str | None = None,
            submit_hotkey: str = "Enter",
        ) -> dict[str, Any]:
            self.actuator_calls += 1
            self.submitted_forms.append((field_name, value, submit_button))
            self._bump_frame()
            return {
                "ok": True,
                "submitted": True,
                "submit_hotkey": submit_hotkey,
                "grounding_source": "a11y",
            }

        def _menu(
            command: str,
            *,
            hotkey: str | None = None,
            menu_path: Sequence[str] | None = None,
            palette_hotkey: str | None = None,
        ) -> dict[str, Any]:
            self.actuator_calls += 1
            entry = {
                "command": command,
                "hotkey": hotkey,
                "menu_path": list(menu_path or ()),
                "palette_hotkey": palette_hotkey,
            }
            self.invoked_commands.append(entry)
            self._bump_frame()
            return {
                "ok": True,
                "grounding_source": "hotkey" if hotkey else "a11y",
                **entry,
            }

        return GhostHandsPrimitiveAdapter(
            launch_fn=_launch,
            switch_tab_fn=_switch_tab,
            edit_cell_fn=_edit_cell,
            drag_fn=_drag,
            submit_form_fn=_submit,
            invoke_menu_fn=_menu,
            capture_frame_fn=self.render_frame,
            capture_state_fn=self.snapshot_state,
        )


def test_cross_os_hotkey_and_accelerator_normalization() -> None:
    assert normalize_os_name("win32") == "windows"
    assert normalize_os_name("darwin") == "macos"
    assert normalize_os_name("linux2") == "linux"

    assert normalize_hotkey("Primary+C", os_name="windows") == "Ctrl+C"
    assert normalize_hotkey("Primary+C", os_name="linux") == "Ctrl+C"
    assert normalize_hotkey("Primary+C", os_name="darwin") == "Cmd+C"

    assert normalize_hotkey("Primary+Shift+P", os_name="windows") == "Ctrl+Shift+P"
    assert normalize_hotkey("Primary+Shift+P", os_name="macos") == "Cmd+Shift+P"
    assert normalize_hotkey("Meta+K", os_name="windows") == "Ctrl+K"
    assert normalize_hotkey("Meta+K", os_name="macos") == "Cmd+K"
    assert normalize_hotkey("Accel+L", os_name="linux") == "Ctrl+L"
    assert normalize_hotkey("Accel+L", os_name="macos") == "Cmd+L"
    assert normalize_hotkey("Ctrl+S", os_name="macos") == "Cmd+S"
    assert normalize_hotkey("Primary+Tab", os_name="macos") == "Cmd+Tab"

    assert resolve_accelerator("save", os_name="windows") == "Ctrl+S"
    assert resolve_accelerator("save", os_name="macos") == "Cmd+S"
    assert resolve_accelerator("redo", os_name="windows") == "Ctrl+Y"
    assert resolve_accelerator("redo", os_name="linux") == "Ctrl+Shift+Z"
    assert resolve_accelerator("redo", os_name="macos") == "Cmd+Shift+Z"
    assert resolve_accelerator("close_window", os_name="windows") == "Alt+F4"
    assert resolve_accelerator("close_window", os_name="macos") == "Cmd+Q"


def test_all_seven_primitives_end_to_end_pipeline() -> None:
    target = StatefulDesktopTarget()
    session = SemanticPrimitiveLibrary(backend=target.as_adapter(), os_name="macos")

    result = session.run_pipeline(
        [
            ("open_app", {"app": "LibreCalc", "window_title": "Q4 Sheet"}),
            ("switch_tab", {"target": "Budget"}),
            ("edit_cell", {"cell": "B2", "value": "4200"}),
            ("submit_form_field", {"field_name": "filter_query", "value": "approved"}),
            ("invoke_menu_command", {"command": "Save", "hotkey": "Primary+S"}),
            (
                "drag_between_windows",
                {
                    "source_window": "Q4 Sheet",
                    "source_target": "row-4",
                    "dest_window": "Summary Board",
                    "dest_target": "drop-zone",
                    "payload": {"row": 4, "total": 4200},
                },
            ),
            (
                "wait_visual_stable",
                {"stable_frames": 3, "poll_interval_ms": 2.0, "timeout_ms": 500.0},
            ),
        ]
    )

    assert result.ok is True
    assert result.paused_at_step is None
    assert result.failed_at_step is None
    assert len(result.steps) == 7

    for receipt in result.steps:
        assert isinstance(receipt, PrimitiveReceipt)
        assert receipt.ok is True
        assert receipt.verified_delta is True
        assert receipt.os_backend == "macos"
        assert receipt.tier_b_paused is False
        assert receipt.verification_status == "verified"
        assert receipt.elapsed_ms >= 0.0
        payload = receipt.to_dict()
        assert payload["primitive"] == receipt.primitive
        assert payload["verified_delta"] is True

    assert target.active_window == "Q4 Sheet"
    assert target.active_tab == "Budget"
    assert target.cells["B2"] == "4200"
    assert target.submitted_forms == [("filter_query", "approved", None)]
    assert target.invoked_commands[0]["hotkey"] == "Cmd+S"
    assert target.invoked_commands[0]["palette_hotkey"] == "Cmd+Shift+P"
    assert len(target.drag_transfers) == 1
    assert len(session.history) == 7


def test_wait_visual_stable_converges_and_times_out() -> None:
    target = StatefulDesktopTarget()
    f1 = _solid_png(8, 8, (10, 20, 30))
    f2 = _solid_png(8, 8, (80, 90, 100))
    f3 = _solid_png(8, 8, (200, 210, 220))
    target._frame_sequence = [f1, f2, f3, f3, f3]

    delta = compute_frame_delta(f1, f2)
    assert delta.changed is True
    assert delta.delta_ratio > 0.5
    assert delta.channel == "png_rgb"

    receipt = wait_visual_stable(
        target.as_adapter(),
        stable_frames=3,
        poll_interval_ms=1.0,
        timeout_ms=500.0,
        os_name="linux",
    )
    assert receipt.ok is True
    assert receipt.verified_delta is True
    assert receipt.verification_status == "verified"
    assert receipt.grounding_source == "visual_stability"
    assert receipt.delta_summary["converged"] is True
    assert receipt.delta_summary["samples"] == 5

    # Continuously changing frames must time out cleanly
    counter = {"n": 0}

    def _never_stable() -> bytes:
        counter["n"] += 1
        c = counter["n"] % 255
        return _solid_png(4, 4, (c, (c + 50) % 255, (c + 100) % 255))

    noisy_adapter = GhostHandsPrimitiveAdapter(capture_frame_fn=_never_stable)
    timeout_receipt = wait_visual_stable(
        noisy_adapter,
        stable_frames=3,
        poll_interval_ms=2.0,
        timeout_ms=30.0,
        os_name="windows",
    )
    assert timeout_receipt.ok is False
    assert timeout_receipt.verified_delta is False
    assert timeout_receipt.verification_status == "timeout"
    assert timeout_receipt.error is not None


@pytest.mark.parametrize(
    ("verb_fn", "args", "kwargs"),
    [
        (
            submit_form_field,
            ("checkout_card", "4111-xxxx"),
            {"submit_button": "Pay Now", "context": {"payment_required": True}},
        ),
        (
            submit_form_field,
            ("password", "secret"),
            {"submit_button": "Sign In", "context": {"login_required": True}},
        ),
        (
            invoke_menu_command,
            ("Delete Production Database",),
            {"context": {"destructive": True}},
        ),
        (
            submit_form_field,
            ("tweet_composer", "Hello world"),
            {"submit_button": "Publish Post", "context": {"external_post": True}},
        ),
    ],
)
def test_tier_b_fail_closed_pauses_with_zero_side_effects(
    verb_fn: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> None:
    target = StatefulDesktopTarget()
    adapter = target.as_adapter()
    guard = PrimitiveTierGuard(policy=TierPolicy())

    receipt = verb_fn(adapter, *args, tier_guard=guard, os_name="windows", **kwargs)
    assert receipt.ok is False
    assert receipt.tier_b_paused is True
    assert receipt.verification_status == "paused_tier_b"
    assert receipt.pause_reason
    assert target.actuator_calls == 0


def test_kill_switch_blocks_primitive_execution(tmp_path: Path) -> None:
    ks = tmp_path / "ghost_hands_kill_switch"
    ks.write_text("engaged", encoding="utf-8")
    target = StatefulDesktopTarget()
    guard = PrimitiveTierGuard(
        policy=TierPolicy(kill_switch_path=ks),
        kill_switch_path=ks,
    )

    with pytest.raises(KillSwitchError):
        open_app(target.as_adapter(), "Notepad", tier_guard=guard, os_name="windows")
    assert target.actuator_calls == 0


def test_live_ghost_hands_wiring_and_package_exports() -> None:
    assert hasattr(gh_pkg, "SemanticPrimitiveLibrary")
    assert hasattr(gh_pkg, "PrimitiveReceipt")
    assert hasattr(gh_pkg, "normalize_hotkey")

    gh = GhostHands()
    lib = gh.primitives
    assert isinstance(lib, SemanticPrimitiveLibrary)
    assert lib is gh.primitives
    assert lib.tier_guard.policy is gh.policy
