"""Pluggable backend adapter and visual frame comparator for semantic primitives."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from fractalpus.ghost_hands.jev_vision_pyramid import load_png_rgb

__all__ = [
    "FrameDelta",
    "GhostHandsPrimitiveAdapter",
    "PrimitiveBackendAdapter",
    "compute_frame_delta",
]

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True)
class FrameDelta:
    """Objective comparison between two consecutive visual frames."""

    changed: bool
    delta_ratio: float
    before_sha256: str
    after_sha256: str
    channel: str


def _decode_frame_bytes(frame: bytes | bytearray) -> tuple[bytes, str]:
    raw = bytes(frame)
    if raw.startswith(_PNG_MAGIC):
        try:
            _w, _h, rgb = load_png_rgb(raw)
            return rgb, "png_rgb"
        except (ValueError, OSError, RuntimeError):
            return raw, "raw_bytes"
    return raw, "raw_bytes"


def compute_frame_delta(
    before_frame: bytes | bytearray,
    after_frame: bytes | bytearray,
) -> FrameDelta:
    """Compute exact byte/pixel delta ratio between two frame buffers."""
    b_raw = bytes(before_frame)
    a_raw = bytes(after_frame)
    b_hash = hashlib.sha256(b_raw).hexdigest()
    a_hash = hashlib.sha256(a_raw).hexdigest()
    if b_hash == a_hash:
        return FrameDelta(
            changed=False,
            delta_ratio=0.0,
            before_sha256=b_hash,
            after_sha256=a_hash,
            channel="sha256_exact",
        )

    b_buf, b_chan = _decode_frame_bytes(b_raw)
    a_buf, a_chan = _decode_frame_bytes(a_raw)
    channel = b_chan if b_chan == a_chan else "raw_bytes"

    total = max(len(b_buf), len(a_buf))
    if total == 0:
        return FrameDelta(
            changed=False,
            delta_ratio=0.0,
            before_sha256=b_hash,
            after_sha256=a_hash,
            channel=channel,
        )

    common = min(len(b_buf), len(a_buf))
    diff_bytes = sum(1 for i in range(common) if b_buf[i] != a_buf[i]) + abs(
        len(b_buf) - len(a_buf)
    )
    ratio = diff_bytes / float(total)
    return FrameDelta(
        changed=ratio > 0.0,
        delta_ratio=round(ratio, 6),
        before_sha256=b_hash,
        after_sha256=a_hash,
        channel=channel,
    )


@runtime_checkable
class PrimitiveBackendAdapter(Protocol):
    """Protocol implemented by runtime backends driving semantic GUI primitives."""

    def launch_app(
        self,
        app: str,
        *,
        args: Sequence[str] | None = None,
        window_title: str | None = None,
    ) -> dict[str, Any]: ...

    def switch_tab(
        self,
        target: str | int,
        *,
        hotkey: str | None = None,
    ) -> dict[str, Any]: ...

    def edit_cell(
        self,
        cell: str,
        value: str,
        *,
        select_all_hotkey: str,
        clear_first: bool = True,
        commit: bool = True,
    ) -> dict[str, Any]: ...

    def drag_between_windows(
        self,
        source_window: str,
        source_target: str,
        dest_window: str,
        dest_target: str,
        *,
        payload: Any = None,
    ) -> dict[str, Any]: ...

    def submit_form_field(
        self,
        field_name: str,
        value: str,
        *,
        submit_button: str | None = None,
        submit_hotkey: str = "Enter",
    ) -> dict[str, Any]: ...

    def invoke_menu_command(
        self,
        command: str,
        *,
        hotkey: str | None = None,
        menu_path: Sequence[str] | None = None,
        palette_hotkey: str | None = None,
    ) -> dict[str, Any]: ...

    def capture_frame(self) -> bytes | None: ...

    def capture_state(self) -> Mapping[str, Any]: ...


@dataclass
class GhostHandsPrimitiveAdapter:
    """Default adapter bridging :class:`GhostHands` or injected callables."""

    ghost_hands: Any = None
    launch_fn: Callable[..., dict[str, Any]] | None = None
    switch_tab_fn: Callable[..., dict[str, Any]] | None = None
    edit_cell_fn: Callable[..., dict[str, Any]] | None = None
    drag_fn: Callable[..., dict[str, Any]] | None = None
    submit_form_fn: Callable[..., dict[str, Any]] | None = None
    invoke_menu_fn: Callable[..., dict[str, Any]] | None = None
    capture_frame_fn: Callable[[], bytes | None] | None = None
    capture_state_fn: Callable[[], Mapping[str, Any]] | None = None
    extra_metadata: dict[str, Any] = field(default_factory=dict)

    def launch_app(
        self,
        app: str,
        *,
        args: Sequence[str] | None = None,
        window_title: str | None = None,
    ) -> dict[str, Any]:
        if self.launch_fn is not None:
            return self.launch_fn(app, args=args, window_title=window_title)
        if self.ghost_hands is not None and hasattr(self.ghost_hands, "desktop_do"):
            return dict(
                self.ghost_hands.desktop_do(
                    action="open_app",
                    target=app,
                    args=list(args or ()),
                    window_title=window_title,
                )
            )
        raise RuntimeError("No launch_app backend configured on GhostHandsPrimitiveAdapter")

    def switch_tab(
        self,
        target: str | int,
        *,
        hotkey: str | None = None,
    ) -> dict[str, Any]:
        if self.switch_tab_fn is not None:
            return self.switch_tab_fn(target, hotkey=hotkey)
        if self.ghost_hands is not None and hasattr(self.ghost_hands, "desktop_do"):
            return dict(
                self.ghost_hands.desktop_do(
                    action="switch_tab",
                    target=str(target),
                    hotkey=hotkey,
                )
            )
        raise RuntimeError("No switch_tab backend configured on GhostHandsPrimitiveAdapter")

    def edit_cell(
        self,
        cell: str,
        value: str,
        *,
        select_all_hotkey: str,
        clear_first: bool = True,
        commit: bool = True,
    ) -> dict[str, Any]:
        if self.edit_cell_fn is not None:
            return self.edit_cell_fn(
                cell,
                value,
                select_all_hotkey=select_all_hotkey,
                clear_first=clear_first,
                commit=commit,
            )
        if self.ghost_hands is not None and hasattr(self.ghost_hands, "desktop_do"):
            return dict(
                self.ghost_hands.desktop_do(
                    action="edit_cell",
                    target=cell,
                    value=value,
                    hotkey=select_all_hotkey,
                    clear_first=clear_first,
                    commit=commit,
                )
            )
        raise RuntimeError("No edit_cell backend configured on GhostHandsPrimitiveAdapter")

    def drag_between_windows(
        self,
        source_window: str,
        source_target: str,
        dest_window: str,
        dest_target: str,
        *,
        payload: Any = None,
    ) -> dict[str, Any]:
        if self.drag_fn is not None:
            return self.drag_fn(
                source_window,
                source_target,
                dest_window,
                dest_target,
                payload=payload,
            )
        if self.ghost_hands is not None and hasattr(self.ghost_hands, "desktop_do"):
            return dict(
                self.ghost_hands.desktop_do(
                    action="drag_between_windows",
                    target=f"{source_window}:{source_target}->{dest_window}:{dest_target}",
                    payload=payload,
                )
            )
        raise RuntimeError(
            "No drag_between_windows backend configured on GhostHandsPrimitiveAdapter"
        )

    def submit_form_field(
        self,
        field_name: str,
        value: str,
        *,
        submit_button: str | None = None,
        submit_hotkey: str = "Enter",
    ) -> dict[str, Any]:
        if self.submit_form_fn is not None:
            return self.submit_form_fn(
                field_name,
                value,
                submit_button=submit_button,
                submit_hotkey=submit_hotkey,
            )
        if self.ghost_hands is not None and hasattr(self.ghost_hands, "desktop_do"):
            return dict(
                self.ghost_hands.desktop_do(
                    action="submit_form_field",
                    target=field_name,
                    value=value,
                    submit_button=submit_button,
                    hotkey=submit_hotkey,
                )
            )
        raise RuntimeError(
            "No submit_form_field backend configured on GhostHandsPrimitiveAdapter"
        )

    def invoke_menu_command(
        self,
        command: str,
        *,
        hotkey: str | None = None,
        menu_path: Sequence[str] | None = None,
        palette_hotkey: str | None = None,
    ) -> dict[str, Any]:
        if self.invoke_menu_fn is not None:
            return self.invoke_menu_fn(
                command,
                hotkey=hotkey,
                menu_path=menu_path,
                palette_hotkey=palette_hotkey,
            )
        if self.ghost_hands is not None and hasattr(self.ghost_hands, "desktop_do"):
            return dict(
                self.ghost_hands.desktop_do(
                    action="invoke_menu_command",
                    target=command,
                    hotkey=hotkey,
                    menu_path=list(menu_path or ()),
                    palette_hotkey=palette_hotkey,
                )
            )
        raise RuntimeError(
            "No invoke_menu_command backend configured on GhostHandsPrimitiveAdapter"
        )

    def capture_frame(self) -> bytes | None:
        if self.capture_frame_fn is not None:
            return self.capture_frame_fn()
        return None

    def capture_state(self) -> Mapping[str, Any]:
        if self.capture_state_fn is not None:
            return self.capture_state_fn()
        return {}
