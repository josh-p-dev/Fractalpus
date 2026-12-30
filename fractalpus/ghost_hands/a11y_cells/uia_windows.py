"""Windows Win32/UIA accessibility extractor cell using pure stdlib ctypes."""

from __future__ import annotations

import sys
import time
from typing import Any

from .base import (
    A11yExtractorCell,
    A11yNode,
    A11yTreeSnapshot,
    normalize_a11y_bbox,
    normalize_a11y_role,
)

_WIN32_CLASS_ROLE_MAP: dict[str, str] = {
    "button": "button",
    "edit": "textbox",
    "richedit": "textbox",
    "richedit20w": "textbox",
    "richedit50w": "textbox",
    "combobox": "combobox",
    "comboboxex32": "combobox",
    "listbox": "listbox",
    "static": "text",
    "syslistview32": "list",
    "systreeview32": "tree",
    "systabcontrol32": "tab",
    "toolbarwindow32": "toolbar",
    "msctls_statusbar32": "status",
    "msctls_progress32": "progressbar",
    "msctls_trackbar32": "slider",
    "msctls_updown32": "spinbutton",
    "scrollbar": "scrollbar",
    "chrome_renderwidgethosthwnd": "document",
    "internet explorer_server": "document",
    "scintilla": "document",
}


def _map_class_to_role(class_name: str) -> str:
    norm = class_name.strip().lower()
    if norm in _WIN32_CLASS_ROLE_MAP:
        return _WIN32_CLASS_ROLE_MAP[norm]
    if "button" in norm:
        return "button"
    if "edit" in norm or "text" in norm:
        return "textbox"
    if "combo" in norm:
        return "combobox"
    if "list" in norm:
        return "list"
    if "tree" in norm:
        return "tree"
    if "tab" in norm:
        return "tab"
    if "toolbar" in norm:
        return "toolbar"
    if "menu" in norm:
        return "menu"
    if "canvas" in norm or "opengl" in norm or "webgl" in norm:
        return "canvas"
    return "custom"


class WindowsUIAExtractorCell(A11yExtractorCell):
    """Pure-stdlib Win32/ctypes accessibility extractor for Windows."""

    platform_key = "win32"
    priority = 10

    def is_available(self) -> bool:
        return sys.platform == "win32"

    def guard_win32_api(self, api_name: str, *, target: str = "") -> None:
        self.guard_readonly_operation(api_name, target=target)

    def extract_tree(
        self,
        *,
        window_handle: Any = None,
        max_depth: int = 6,
        max_nodes: int = 512,
        timeout_ms: float = 120.0,
    ) -> A11yTreeSnapshot:
        t0 = time.perf_counter()
        if sys.platform != "win32":
            return A11yTreeSnapshot(
                platform="win32",
                nodes=(),
                backend="win32_ctypes",
                complete=False,
                error="platform_unavailable",
                extracted_at_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )

        import ctypes
        from ctypes import wintypes

        deadline = t0 + max(timeout_ms, 1.0) / 1000.0
        nodes: list[A11yNode] = []
        complete = True
        root_title = ""
        error_msg: str | None = None

        try:
            user32 = ctypes.windll.user32

            EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def _get_text(hwnd: Any) -> str:
                try:
                    length = int(user32.GetWindowTextLengthW(hwnd))
                    if length <= 0:
                        return ""
                    buf = ctypes.create_unicode_buffer(min(length + 1, 512))
                    user32.GetWindowTextW(hwnd, buf, len(buf))
                    return buf.value
                except (AttributeError, OSError, TypeError, ValueError, ctypes.ArgumentError):
                    return ""

            def _get_class(hwnd: Any) -> str:
                try:
                    buf = ctypes.create_unicode_buffer(256)
                    user32.GetClassNameW(hwnd, buf, 256)
                    return buf.value
                except (AttributeError, OSError, TypeError, ValueError, ctypes.ArgumentError):
                    return ""

            def _get_rect(hwnd: Any) -> tuple[int, int, int, int]:
                try:
                    rect = wintypes.RECT()
                    if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                        return (
                            int(rect.left),
                            int(rect.top),
                            int(rect.right - rect.left),
                            int(rect.bottom - rect.top),
                        )
                except (AttributeError, OSError, TypeError, ValueError, ctypes.ArgumentError):
                    return (0, 0, 0, 0)
                return (0, 0, 0, 0)

            def _record(hwnd: Any, path: str) -> None:
                nonlocal complete
                if len(nodes) >= max_nodes or time.perf_counter() >= deadline:
                    complete = False
                    return
                try:
                    visible = bool(user32.IsWindowVisible(hwnd))
                    enabled = bool(user32.IsWindowEnabled(hwnd))
                    class_name = _get_class(hwnd)
                    name = _get_text(hwnd)
                    bbox = normalize_a11y_bbox(_get_rect(hwnd))
                    role = normalize_a11y_role(_map_class_to_role(class_name))
                    states: list[str] = []
                    if enabled:
                        states.append("enabled")
                    else:
                        states.append("disabled")
                    if visible:
                        states.append("visible")
                    nodes.append(
                        A11yNode(
                            node_id=f"hwnd:{int(hwnd or 0)}",
                            role=role,
                            name=name,
                            bbox=bbox,
                            states=tuple(states),
                            control_type=class_name,
                            platform="win32",
                            automation_id=str(int(hwnd or 0)),
                            structural_path=path,
                            enabled=enabled,
                            visible=visible,
                            metadata={"class_name": class_name},
                        )
                    )
                except (AttributeError, OSError, TypeError, ValueError, ctypes.ArgumentError):
                    return

            def _enum_children(parent_hwnd: Any, parent_path: str, depth: int) -> None:
                nonlocal complete
                if depth > max_depth or len(nodes) >= max_nodes or time.perf_counter() >= deadline:
                    if len(nodes) >= max_nodes or time.perf_counter() >= deadline:
                        complete = False
                    return

                def _child_cb(child_hwnd: Any, _lparam: Any) -> bool:
                    nonlocal complete
                    if len(nodes) >= max_nodes or time.perf_counter() >= deadline:
                        complete = False
                        return False
                    idx = len(nodes)
                    child_path = f"{parent_path}/{idx}"
                    _record(child_hwnd, child_path)
                    return True

                try:
                    self.guard_win32_api("EnumChildWindows")
                    cb = EnumWindowsProc(_child_cb)
                    user32.EnumChildWindows(parent_hwnd, cb, 0)
                except (AttributeError, OSError, TypeError, ValueError, ctypes.ArgumentError):
                    return

            target_hwnd = window_handle
            if target_hwnd is None:
                try:
                    self.guard_win32_api("GetForegroundWindow")
                    target_hwnd = user32.GetForegroundWindow()
                except (AttributeError, OSError, TypeError, ValueError, ctypes.ArgumentError):
                    target_hwnd = None

            if target_hwnd:
                root_title = _get_text(target_hwnd)
                _record(target_hwnd, "root")
                _enum_children(target_hwnd, "root", 1)
            else:
                def _top_cb(hwnd: Any, _lparam: Any) -> bool:
                    nonlocal complete
                    if len(nodes) >= max_nodes or time.perf_counter() >= deadline:
                        complete = False
                        return False
                    _record(hwnd, f"win/{len(nodes)}")
                    return True

                cb = EnumWindowsProc(_top_cb)
                user32.EnumWindows(cb, 0)
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError, ctypes.ArgumentError) as exc:
            complete = False
            error_msg = str(exc)

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return A11yTreeSnapshot(
            platform="win32",
            nodes=tuple(nodes),
            root_window=root_title,
            extracted_at_ms=elapsed_ms,
            backend="win32_ctypes",
            complete=complete,
            error=error_msg,
        )


__all__ = ["WindowsUIAExtractorCell"]
