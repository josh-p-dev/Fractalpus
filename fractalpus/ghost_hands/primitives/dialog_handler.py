"""Generic OS-level dialog interaction primitive with Canon Law 1 hardware-input purity."""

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
    "DialogFieldInput",
    "DialogHandler",
    "DialogInteractionResult",
    "handle_dialog",
]

_DEFAULT_BACKEND_BY_OS: dict[str, str] = {
    "windows": "sendinput",
    "macos": "cgevent",
    "linux": "uinput",
}


def _default_backend(os_name: str) -> str:
    return _DEFAULT_BACKEND_BY_OS.get(os_name, "uinput")


@dataclass(frozen=True)
class DialogFieldInput:
    """Single field entry to populate inside a dialog."""

    label: str
    value: str
    xy: tuple[int, int] | None = None
    clear_first: bool = True


@dataclass(frozen=True)
class DialogInteractionResult:
    """Immutable receipt produced by :class:`DialogHandler.interact`."""

    ok: bool
    dialog_kind: str
    action_taken: str
    fields_filled: tuple[str, ...]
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
            "dialog_kind": self.dialog_kind,
            "action_taken": self.action_taken,
            "fields_filled": list(self.fields_filled),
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


class DialogHandler:
    """Interact with modal/file/confirm dialogs using OS hardware input events."""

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

    def interact(
        self,
        *,
        dialog_kind: str = "modal",
        fields: Sequence[DialogFieldInput] = (),
        confirm_button: str = "OK",
        confirm_xy: tuple[int, int] | None = None,
        dismiss: bool = False,
        pre_frame: bytes | bytearray | None = None,
        post_frame: bytes | bytearray | None = None,
    ) -> DialogInteractionResult:
        """Populate optional fields and confirm or dismiss a dialog."""
        pre_bytes = self._capture(pre_frame)
        events: list[dict[str, Any]] = []
        fields_filled: list[str] = []
        grounding_source = "explicit"
        used_vision = False

        if dismiss:
            self._emit(
                {"action": "key_press", "backend": self.backend, "key": "Esc"},
                events,
            )
            action_taken = "dismiss"
            grounding_source = "keyboard"
        else:
            select_all_chord = resolve_accelerator("select_all", os_name=self.os_name)
            for field in fields:
                coords = field.xy
                if coords is None and self.grounder is not None:
                    grounded = self.grounder(field.label, pre_bytes)
                    if grounded is not None:
                        coords = (int(grounded[0]), int(grounded[1]))
                        used_vision = True

                if coords is not None:
                    fx, fy = coords
                    self._emit(
                        {
                            "action": "mouse_move",
                            "backend": self.backend,
                            "x": fx,
                            "y": fy,
                        },
                        events,
                    )
                    self._emit(
                        {
                            "action": "mouse_click",
                            "backend": self.backend,
                            "button": "left",
                            "x": fx,
                            "y": fy,
                        },
                        events,
                    )
                else:
                    self._emit(
                        {"action": "key_press", "backend": self.backend, "key": "Tab"},
                        events,
                    )

                if field.clear_first:
                    self._emit(
                        {
                            "action": "key_chord",
                            "backend": self.backend,
                            "chord": select_all_chord,
                        },
                        events,
                    )
                    self._emit(
                        {
                            "action": "key_press",
                            "backend": self.backend,
                            "key": "Backspace",
                        },
                        events,
                    )

                for ch in field.value:
                    self._emit(
                        {"action": "key_press", "backend": self.backend, "key": ch},
                        events,
                    )
                fields_filled.append(field.label)

            target_xy = confirm_xy
            if target_xy is None and confirm_button and self.grounder is not None:
                grounded = self.grounder(confirm_button, pre_bytes)
                if grounded is not None:
                    target_xy = (int(grounded[0]), int(grounded[1]))
                    used_vision = True

            if target_xy is not None:
                bx, by = target_xy
                self._emit(
                    {"action": "mouse_move", "backend": self.backend, "x": bx, "y": by},
                    events,
                )
                self._emit(
                    {
                        "action": "mouse_click",
                        "backend": self.backend,
                        "button": "left",
                        "x": bx,
                        "y": by,
                    },
                    events,
                )
                action_taken = f"click:{confirm_button}"
            else:
                self._emit(
                    {"action": "key_press", "backend": self.backend, "key": "Enter"},
                    events,
                )
                action_taken = f"confirm:{confirm_button}"

            if used_vision:
                grounding_source = "vision_grounder"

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

        return DialogInteractionResult(
            ok=ok,
            dialog_kind=dialog_kind,
            action_taken=action_taken,
            fields_filled=tuple(fields_filled),
            hardware_input_events=tuple(events),
            frame_delta=frame_delta,
            purity_verdict=verdict,
            exit_code=exit_code,
            grounding_source=grounding_source,
            vision_model=MODEL_SLUG_JEV_1_16_0,
            error=error,
        )


def handle_dialog(**kwargs: Any) -> DialogInteractionResult:
    """Convenience wrapper around :class:`DialogHandler.interact`."""
    handler_kwargs: dict[str, Any] = {}
    for key in ("backend", "os_name", "grounder", "capture_frame", "hardware_emitter"):
        if key in kwargs:
            handler_kwargs[key] = kwargs.pop(key)
    return DialogHandler(**handler_kwargs).interact(**kwargs)
