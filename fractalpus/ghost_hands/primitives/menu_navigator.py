"""Generic OS-level menu navigation primitive with Canon Law 1 hardware-input purity."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityVerdict,
    verify_input_purity,
)
from fractalpus.ghost_hands.primitives.adapters import FrameDelta, compute_frame_delta
from fractalpus.ghost_hands.primitives.hotkeys import (
    normalize_os_name,
    resolve_accelerator,
)

__all__ = [
    "MenuNavigationResult",
    "MenuNavigator",
    "MenuTarget",
    "navigate_menu",
]

_DEFAULT_BACKEND_BY_OS: dict[str, str] = {
    "windows": "sendinput",
    "macos": "cgevent",
    "linux": "uinput",
}


def _default_backend(os_name: str) -> str:
    return _DEFAULT_BACKEND_BY_OS.get(os_name, "uinput")


@dataclass(frozen=True)
class MenuTarget:
    """Single target node within a hierarchical menu path."""

    label: str
    x: int | None = None
    y: int | None = None
    shortcut: str | None = None


@dataclass(frozen=True)
class MenuNavigationResult:
    """Immutable receipt produced by :class:`MenuNavigator.navigate`."""

    ok: bool
    menu_path: tuple[str, ...]
    resolved_steps: tuple[dict[str, Any], ...]
    hardware_input_events: tuple[dict[str, Any], ...]
    frame_delta: FrameDelta
    purity_verdict: InputPurityVerdict
    exit_code: int
    grounding_source: str
    vision_model: str = MODEL_SLUG_JEV_1_16_0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "menu_path": list(self.menu_path),
            "resolved_steps": list(self.resolved_steps),
            "hardware_input_events": list(self.hardware_input_events),
            "frame_delta": {
                "changed": self.frame_delta.changed,
                "delta_ratio": self.frame_delta.delta_ratio,
                "before_sha256": self.frame_delta.before_sha256,
                "after_sha256": self.frame_delta.after_sha256,
                "channel": self.frame_delta.channel,
            },
            "purity_verdict": self.purity_verdict.to_dict(),
            "exit_code": self.exit_code,
            "grounding_source": self.grounding_source,
            "vision_model": self.vision_model,
            "error": self.error,
        }


def _normalize_target(item: str | MenuTarget) -> MenuTarget:
    if isinstance(item, MenuTarget):
        return item
    return MenuTarget(label=str(item))


class MenuNavigator:
    """Navigate hierarchical or context menus using OS hardware input events."""

    def __init__(
        self,
        backend: str | None = None,
        os_name: str | None = None,
        grounder: Callable[[str, bytes], tuple[int, int] | None] | None = None,
        capture_frame: Callable[[], bytes | None] | None = None,
        hardware_emitter: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.os_name = normalize_os_name(os_name)
        self.backend = backend if backend is not None else _default_backend(self.os_name)
        self.grounder = grounder
        self.capture_frame = capture_frame
        self.hardware_emitter = hardware_emitter

    def _capture(self, explicit: bytes | bytearray | None) -> bytes:
        if explicit is not None:
            return bytes(explicit)
        if self.capture_frame is not None:
            captured = self.capture_frame()
            if captured is not None:
                return bytes(captured)
        return b""

    def _emit(self, event: dict[str, Any], events: list[dict[str, Any]]) -> None:
        if self.hardware_emitter is not None:
            self.hardware_emitter(event)
        events.append(event)

    def navigate(
        self,
        menu_path: Sequence[str | MenuTarget],
        *,
        context_click_xy: tuple[int, int] | None = None,
        use_keyboard_arrows: bool = False,
        pre_frame: bytes | bytearray | None = None,
        post_frame: bytes | bytearray | None = None,
    ) -> MenuNavigationResult:
        """Traverse ``menu_path`` and verify Canon Law 1 input purity."""
        targets = tuple(_normalize_target(item) for item in menu_path)
        labels = tuple(t.label for t in targets)
        pre_bytes = self._capture(pre_frame)

        events: list[dict[str, Any]] = []
        resolved_steps: list[dict[str, Any]] = []
        grounding_source = "explicit"
        used_vision = False

        if context_click_xy is not None:
            cx, cy = context_click_xy
            self._emit(
                {"action": "mouse_move", "backend": self.backend, "x": cx, "y": cy},
                events,
            )
            self._emit(
                {
                    "action": "mouse_click",
                    "backend": self.backend,
                    "button": "right",
                    "x": cx,
                    "y": cy,
                },
                events,
            )
            resolved_steps.append(
                {"kind": "context_click", "x": cx, "y": cy, "backend": self.backend}
            )

        for idx, target in enumerate(targets):
            if target.shortcut:
                chord = resolve_accelerator(target.shortcut, os_name=self.os_name)
                self._emit(
                    {"action": "key_chord", "backend": self.backend, "chord": chord},
                    events,
                )
                resolved_steps.append(
                    {
                        "index": idx,
                        "label": target.label,
                        "kind": "shortcut",
                        "chord": chord,
                    }
                )
                continue

            if use_keyboard_arrows:
                key = "Right" if idx > 0 else "Down"
                self._emit(
                    {"action": "key_press", "backend": self.backend, "key": key},
                    events,
                )
                if idx == len(targets) - 1:
                    self._emit(
                        {"action": "key_press", "backend": self.backend, "key": "Enter"},
                        events,
                    )
                resolved_steps.append(
                    {
                        "index": idx,
                        "label": target.label,
                        "kind": "keyboard_arrow",
                        "key": key,
                    }
                )
                continue

            coords: tuple[int, int] | None = None
            step_source = "explicit"
            if target.x is not None and target.y is not None:
                coords = (target.x, target.y)
            elif self.grounder is not None:
                grounded = self.grounder(target.label, pre_bytes)
                if grounded is not None:
                    coords = (int(grounded[0]), int(grounded[1]))
                    step_source = "vision_grounder"
                    used_vision = True

            if coords is not None:
                gx, gy = coords
                self._emit(
                    {"action": "mouse_move", "backend": self.backend, "x": gx, "y": gy},
                    events,
                )
                self._emit(
                    {
                        "action": "mouse_click",
                        "backend": self.backend,
                        "button": "left",
                        "x": gx,
                        "y": gy,
                    },
                    events,
                )
                resolved_steps.append(
                    {
                        "index": idx,
                        "label": target.label,
                        "kind": "pointer_click",
                        "x": gx,
                        "y": gy,
                        "source": step_source,
                    }
                )
            else:
                self._emit(
                    {"action": "key_press", "backend": self.backend, "key": "Enter"},
                    events,
                )
                resolved_steps.append(
                    {
                        "index": idx,
                        "label": target.label,
                        "kind": "keyboard_fallback",
                        "key": "Enter",
                    }
                )

        if used_vision:
            grounding_source = "vision_grounder"
        elif use_keyboard_arrows and not any(t.shortcut for t in targets):
            grounding_source = "keyboard"

        post_bytes = self._capture(post_frame)
        frame_delta = compute_frame_delta(pre_bytes, post_bytes)

        receipt: dict[str, Any] = {
            "ok": True,
            "hardware_input_events": events,
            "pre_capture_sha256": frame_delta.before_sha256,
            "post_capture_sha256": frame_delta.after_sha256,
            "pixel_delta": frame_delta.delta_ratio,
        }
        verdict = verify_input_purity(receipt)
        ok = verdict.ok
        exit_code = 0 if ok else (verdict.exit_code or INPUT_PURITY_EXIT_CODE)
        error = None if ok else verdict.reason

        return MenuNavigationResult(
            ok=ok,
            menu_path=labels,
            resolved_steps=tuple(resolved_steps),
            hardware_input_events=tuple(events),
            frame_delta=frame_delta,
            purity_verdict=verdict,
            exit_code=exit_code,
            grounding_source=grounding_source,
            vision_model=MODEL_SLUG_JEV_1_16_0,
            error=error,
        )


def navigate_menu(
    menu_path: Sequence[str | MenuTarget],
    **kwargs: Any,
) -> MenuNavigationResult:
    """Convenience wrapper around :class:`MenuNavigator.navigate`."""
    nav_kwargs: dict[str, Any] = {}
    for key in ("backend", "os_name", "grounder", "capture_frame", "hardware_emitter"):
        if key in kwargs:
            nav_kwargs[key] = kwargs.pop(key)
    return MenuNavigator(**nav_kwargs).navigate(menu_path, **kwargs)
