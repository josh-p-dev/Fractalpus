"""General-purpose canvas drag-and-drop motor primitive (Canon Law 1).

Emits OS hardware-input telemetry for pointer moves, modifier chords, button
down/drag waypoints, and button up, then verifies visual pixel delta and
hardware-input purity via :func:`verify_input_purity`.
"""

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
from fractalpus.ghost_hands.primitives.adapters import (
    FrameDelta,
    compute_frame_delta,
)
from fractalpus.ghost_hands.primitives.hotkeys import (
    normalize_os_name,
    parse_hotkey_tokens,
)

__all__ = [
    "CanvasPoint",
    "DragDropCanvas",
    "DragDropResult",
    "drag_on_canvas",
]

_DEFAULT_BACKEND_BY_OS: dict[str, str] = {
    "windows": "sendinput",
    "macos": "cgevent",
    "linux": "uinput",
}


def _default_backend_for_os(os_name: str) -> str:
    return _DEFAULT_BACKEND_BY_OS.get(os_name, "uinput")


@dataclass(frozen=True)
class CanvasPoint:
    """2D screen or canvas coordinate."""

    x: int
    y: int


@dataclass(frozen=True)
class DragDropResult:
    """Immutable receipt returned by :meth:`DragDropCanvas.drag`."""

    ok: bool
    gesture_kind: str
    start: CanvasPoint
    end: CanvasPoint
    waypoints: tuple[CanvasPoint, ...]
    modifiers: tuple[str, ...]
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
            "gesture_kind": self.gesture_kind,
            "start": {"x": self.start.x, "y": self.start.y},
            "end": {"x": self.end.x, "y": self.end.y},
            "waypoints": [{"x": pt.x, "y": pt.y} for pt in self.waypoints],
            "modifiers": list(self.modifiers),
            "hardware_input_events": [dict(ev) for ev in self.hardware_input_events],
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


class DragDropCanvas:
    """OS-native hardware drag-and-drop primitive with Canon Law 1 verification."""

    def __init__(
        self,
        backend: str | None = None,
        os_name: str | None = None,
        capture_frame: Callable[[], bytes | bytearray | None] | None = None,
        hardware_emitter: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self.os_name = normalize_os_name(os_name)
        self.backend = (
            backend.strip().lower()
            if isinstance(backend, str) and backend.strip()
            else _default_backend_for_os(self.os_name)
        )
        self._capture_frame = capture_frame
        self._hardware_emitter = hardware_emitter

    @staticmethod
    def interpolate_trajectory(
        start: CanvasPoint,
        end: CanvasPoint,
        *,
        steps: int = 8,
    ) -> tuple[CanvasPoint, ...]:
        """Linearly interpolate waypoints from ``start`` to ``end`` inclusive."""
        if steps < 1:
            return (start, end)
        points: list[CanvasPoint] = []
        for idx in range(steps + 1):
            t = idx / float(steps)
            x = round(start.x + (end.x - start.x) * t)
            y = round(start.y + (end.y - start.y) * t)
            points.append(CanvasPoint(x=int(x), y=int(y)))
        return tuple(points)

    def _emit_event(self, event: dict[str, Any]) -> dict[str, Any]:
        if self._hardware_emitter is not None:
            self._hardware_emitter(dict(event))
        return event

    def _resolve_frame(self, explicit: bytes | bytearray | None) -> bytes:
        if explicit is not None:
            return bytes(explicit)
        if self._capture_frame is not None:
            captured = self._capture_frame()
            if captured is not None:
                return bytes(captured)
        return b""

    def drag(
        self,
        start: CanvasPoint,
        end: CanvasPoint,
        *,
        gesture_kind: str = "drag_drop",
        steps: int = 8,
        modifiers: Sequence[str] = (),
        button: str = "left",
        pre_frame: bytes | bytearray | None = None,
        post_frame: bytes | bytearray | None = None,
    ) -> DragDropResult:
        """Execute a hardware drag gesture from ``start`` to ``end``."""
        waypoints = self.interpolate_trajectory(start, end, steps=steps)
        normalized_mods: list[str] = []
        for raw_mod in modifiers:
            for token in parse_hotkey_tokens(raw_mod, os_name=self.os_name):
                if token not in normalized_mods:
                    normalized_mods.append(token)
        mod_tuple = tuple(normalized_mods)

        pre_bytes = self._resolve_frame(pre_frame)
        events: list[dict[str, Any]] = []

        for mod in mod_tuple:
            events.append(
                self._emit_event(
                    {
                        "action": "key_down",
                        "backend": self.backend,
                        "key": mod,
                        "os": self.os_name,
                    }
                )
            )

        events.append(
            self._emit_event(
                {
                    "action": "mouse_move",
                    "backend": self.backend,
                    "x": start.x,
                    "y": start.y,
                    "os": self.os_name,
                }
            )
        )
        events.append(
            self._emit_event(
                {
                    "action": "mouse_down",
                    "backend": self.backend,
                    "button": button,
                    "x": start.x,
                    "y": start.y,
                    "os": self.os_name,
                }
            )
        )
        for pt in waypoints[1:]:
            events.append(
                self._emit_event(
                    {
                        "action": "mouse_drag",
                        "backend": self.backend,
                        "button": button,
                        "x": pt.x,
                        "y": pt.y,
                        "gesture_kind": gesture_kind,
                        "os": self.os_name,
                    }
                )
            )
        events.append(
            self._emit_event(
                {
                    "action": "mouse_up",
                    "backend": self.backend,
                    "button": button,
                    "x": end.x,
                    "y": end.y,
                    "os": self.os_name,
                }
            )
        )

        for mod in reversed(mod_tuple):
            events.append(
                self._emit_event(
                    {
                        "action": "key_up",
                        "backend": self.backend,
                        "key": mod,
                        "os": self.os_name,
                    }
                )
            )

        post_bytes = self._resolve_frame(post_frame)
        frame_delta = compute_frame_delta(pre_bytes, post_bytes)
        verdict = verify_input_purity(
            {
                "ok": True,
                "hardware_input_events": events,
                "pre_capture_sha256": frame_delta.before_sha256,
                "post_capture_sha256": frame_delta.after_sha256,
                "pixel_delta": frame_delta.delta_ratio,
            }
        )
        ok = verdict.ok
        exit_code = 0 if ok else (verdict.exit_code or INPUT_PURITY_EXIT_CODE)
        error = None if ok else verdict.reason

        return DragDropResult(
            ok=ok,
            gesture_kind=gesture_kind,
            start=start,
            end=end,
            waypoints=waypoints,
            modifiers=mod_tuple,
            hardware_input_events=tuple(events),
            frame_delta=frame_delta,
            purity_verdict=verdict,
            exit_code=exit_code,
            grounding_source="jev_vision_pyramid",
            vision_model=MODEL_SLUG_JEV_1_16_0,
            error=error,
        )


def drag_on_canvas(
    start: CanvasPoint,
    end: CanvasPoint,
    **kwargs: Any,
) -> DragDropResult:
    """Convenience wrapper executing :meth:`DragDropCanvas.drag`."""
    backend = kwargs.pop("backend", None)
    os_name = kwargs.pop("os_name", None)
    capture_frame = kwargs.pop("capture_frame", None)
    hardware_emitter = kwargs.pop("hardware_emitter", None)
    canvas = DragDropCanvas(
        backend=backend,
        os_name=os_name,
        capture_frame=capture_frame,
        hardware_emitter=hardware_emitter,
    )
    return canvas.drag(start, end, **kwargs)
