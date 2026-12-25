"""Dual concurrent tkinter windows and optional Win32 modal bleed canary."""

from __future__ import annotations

import argparse
import ctypes
import sys
import threading
import time
from typing import Any


def _trigger_win32_modal(title: str = "Ghost Hands Modal Canary") -> None:
    if sys.platform != "win32":
        return
    try:
        # MB_OK | MB_ICONINFORMATION | MB_SETFOREGROUND
        ctypes.windll.user32.MessageBoxW(0, "Modal bleed canary (#32770).", title, 0x00010040)
    except (OSError, AttributeError):
        pass


def run_modal_bleed(
    mode: str = "dual",
    auto_close_sec: float | None = None,
) -> dict[str, Any]:
    """Run dual concurrent windows (Window A / Window B) with optional Win32 modal."""
    import tkinter as tk

    events: dict[str, Any] = {
        "fixture": "win32_modal_bleed",
        "mode": mode,
        "window_a": {"clicks": [], "keys": []},
        "window_b": {"clicks": [], "keys": []},
    }

    root = tk.Tk()
    root.title("Bleed Canary - Window A")
    root.geometry("320x200+60+60")
    tk.Label(root, text="Window A (Target)").pack(pady=16)

    win_b = tk.Toplevel(root)
    win_b.title("Bleed Canary - Window B")
    win_b.geometry("320x200+420+60")
    tk.Label(win_b, text="Window B (Bleed Canary)").pack(pady=16)

    def _bind_window(win: Any, bucket: str) -> None:
        def on_click(event: Any) -> None:
            events[bucket]["clicks"].append(
                {"x": int(event.x), "y": int(event.y), "ts": time.time()}
            )

        def on_key(event: Any) -> None:
            events[bucket]["keys"].append(
                {"keysym": str(event.keysym), "char": str(event.char), "ts": time.time()}
            )

        win.bind("<Button-1>", on_click, add="+")
        win.bind("<KeyPress>", on_key, add="+")

    _bind_window(root, "window_a")
    _bind_window(win_b, "window_b")

    if mode == "modal" and sys.platform == "win32":
        def _spawn_modal() -> None:
            threading.Thread(
                target=_trigger_win32_modal,
                daemon=True,
            ).start()

        root.after(100, _spawn_modal)

    def on_close() -> None:
        try:
            win_b.destroy()
        except Exception:
            pass
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    win_b.protocol("WM_DELETE_WINDOW", on_close)

    if auto_close_sec is not None and auto_close_sec >= 0:
        root.after(int(auto_close_sec * 1000), on_close)

    root.mainloop()
    return events


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("dual", "modal"), default="dual")
    parser.add_argument("--auto-close-sec", type=float, default=None)
    args = parser.parse_args(argv)
    run_modal_bleed(mode=args.mode, auto_close_sec=args.auto_close_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
