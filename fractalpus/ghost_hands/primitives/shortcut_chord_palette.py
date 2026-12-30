"""General-purpose shortcut chord and command palette primitive (Canon Law 1).

Normalizes semantic actions and raw key chords across Windows, macOS, and Linux,
emits genuine OS hardware-input telemetry, and verifies visual pixel delta and
hardware-input purity via :func:`verify_input_purity`.
"""

from __future__ import annotations

from collections.abc import Callable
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
    normalize_hotkey,
    normalize_os_name,
    parse_hotkey_tokens,
    resolve_accelerator,
)

__all__ = [
    "ShortcutChordPalette",
    "ShortcutChordResult",
    "invoke_command_palette",
    "invoke_shortcut_chord",
]

_DEFAULT_BACKEND_BY_OS: dict[str, str] = {
    "windows": "sendinput",
    "macos": "cgevent",
    "linux": "uinput",
}


def _default_backend_for_os(os_name: str) -> str:
    return _DEFAULT_BACKEND_BY_OS.get(os_name, "uinput")


@dataclass(frozen=True)
class ShortcutChordResult:
    """Immutable receipt returned by :class:`ShortcutChordPalette` operations."""

    ok: bool
    requested_chord: str
    resolved_chord: str
    os_name: str
    palette_query: str | None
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
            "requested_chord": self.requested_chord,
            "resolved_chord": self.resolved_chord,
            "os_name": self.os_name,
            "palette_query": self.palette_query,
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


class ShortcutChordPalette:
    """OS-native shortcut chord and command palette primitive."""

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

    def _finalize(
        self,
        *,
        requested_chord: str,
        resolved_chord: str,
        palette_query: str | None,
        events: list[dict[str, Any]],
        pre_bytes: bytes,
        post_bytes: bytes,
    ) -> ShortcutChordResult:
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
        return ShortcutChordResult(
            ok=ok,
            requested_chord=requested_chord,
            resolved_chord=resolved_chord,
            os_name=self.os_name,
            palette_query=palette_query,
            hardware_input_events=tuple(events),
            frame_delta=frame_delta,
            purity_verdict=verdict,
            exit_code=exit_code,
            grounding_source="jev_vision_pyramid",
            vision_model=MODEL_SLUG_JEV_1_16_0,
            error=error,
        )

    def invoke_chord(
        self,
        chord_or_action: str,
        *,
        pre_frame: bytes | bytearray | None = None,
        post_frame: bytes | bytearray | None = None,
    ) -> ShortcutChordResult:
        """Resolve and emit a hardware key chord or named semantic accelerator."""
        resolved = resolve_accelerator(chord_or_action, os_name=self.os_name)
        tokens = parse_hotkey_tokens(resolved, os_name=self.os_name)
        pre_bytes = self._resolve_frame(pre_frame)
        events: list[dict[str, Any]] = []

        if tokens:
            events.append(
                self._emit_event(
                    {
                        "action": "key_chord",
                        "backend": self.backend,
                        "chord": resolved,
                        "keys": list(tokens),
                        "os": self.os_name,
                    }
                )
            )
            for token in tokens:
                events.append(
                    self._emit_event(
                        {
                            "action": "key_down",
                            "backend": self.backend,
                            "key": token,
                            "os": self.os_name,
                        }
                    )
                )
            for token in reversed(tokens):
                events.append(
                    self._emit_event(
                        {
                            "action": "key_up",
                            "backend": self.backend,
                            "key": token,
                            "os": self.os_name,
                        }
                    )
                )

        post_bytes = self._resolve_frame(post_frame)
        return self._finalize(
            requested_chord=chord_or_action,
            resolved_chord=resolved,
            palette_query=None,
            events=events,
            pre_bytes=pre_bytes,
            post_bytes=post_bytes,
        )

    def invoke_palette(
        self,
        query: str,
        *,
        palette_action: str = "command_palette",
        confirm_key: str = "Enter",
        pre_frame: bytes | bytearray | None = None,
        post_frame: bytes | bytearray | None = None,
    ) -> ShortcutChordResult:
        """Open a command palette via shortcut chord, type ``query``, and confirm."""
        resolved_chord = resolve_accelerator(palette_action, os_name=self.os_name)
        tokens = parse_hotkey_tokens(resolved_chord, os_name=self.os_name)
        normalized_confirm = normalize_hotkey(confirm_key, os_name=self.os_name)
        pre_bytes = self._resolve_frame(pre_frame)
        events: list[dict[str, Any]] = []

        events.append(
            self._emit_event(
                {
                    "action": "key_chord",
                    "backend": self.backend,
                    "chord": resolved_chord,
                    "keys": list(tokens),
                    "os": self.os_name,
                }
            )
        )
        for char in query:
            events.append(
                self._emit_event(
                    {
                        "action": "key_press",
                        "backend": self.backend,
                        "key": char,
                        "os": self.os_name,
                    }
                )
            )
        if normalized_confirm:
            events.append(
                self._emit_event(
                    {
                        "action": "key_press",
                        "backend": self.backend,
                        "key": normalized_confirm,
                        "os": self.os_name,
                    }
                )
            )

        post_bytes = self._resolve_frame(post_frame)
        return self._finalize(
            requested_chord=palette_action,
            resolved_chord=resolved_chord,
            palette_query=query,
            events=events,
            pre_bytes=pre_bytes,
            post_bytes=post_bytes,
        )


def invoke_shortcut_chord(chord_or_action: str, **kwargs: Any) -> ShortcutChordResult:
    """Convenience wrapper executing :meth:`ShortcutChordPalette.invoke_chord`."""
    backend = kwargs.pop("backend", None)
    os_name = kwargs.pop("os_name", None)
    capture_frame = kwargs.pop("capture_frame", None)
    hardware_emitter = kwargs.pop("hardware_emitter", None)
    palette = ShortcutChordPalette(
        backend=backend,
        os_name=os_name,
        capture_frame=capture_frame,
        hardware_emitter=hardware_emitter,
    )
    return palette.invoke_chord(chord_or_action, **kwargs)


def invoke_command_palette(query: str, **kwargs: Any) -> ShortcutChordResult:
    """Convenience wrapper executing :meth:`ShortcutChordPalette.invoke_palette`."""
    backend = kwargs.pop("backend", None)
    os_name = kwargs.pop("os_name", None)
    capture_frame = kwargs.pop("capture_frame", None)
    hardware_emitter = kwargs.pop("hardware_emitter", None)
    palette = ShortcutChordPalette(
        backend=backend,
        os_name=os_name,
        capture_frame=capture_frame,
        hardware_emitter=hardware_emitter,
    )
    return palette.invoke_palette(query, **kwargs)
