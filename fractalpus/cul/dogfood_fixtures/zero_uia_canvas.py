"""Zero-UIA single-canvas fixture with ground-truth target bboxes."""

from __future__ import annotations

import argparse
import json
import os
import time
from typing import Any

DEFAULT_TARGETS: list[dict[str, Any]] = [
    {"id": "target_red", "label": "Red Swatch", "color": "#d9534f", "x1": 40, "y1": 40, "x2": 160, "y2": 140},
    {"id": "target_green", "label": "Green Swatch", "color": "#5cb85c", "x1": 200, "y1": 40, "x2": 320, "y2": 140},
    {"id": "target_blue", "label": "Blue Swatch", "color": "#428bca", "x1": 360, "y1": 40, "x2": 480, "y2": 140},
    {"id": "target_amber", "label": "Amber Swatch", "color": "#f0ad4e", "x1": 40, "y1": 180, "x2": 220, "y2": 290},
    {"id": "target_purple", "label": "Purple Swatch", "color": "#7b61ff", "x1": 260, "y1": 180, "x2": 480, "y2": 290},
]


def _target_with_center(target: dict[str, Any]) -> dict[str, Any]:
    x1, y1, x2, y2 = target["x1"], target["y1"], target["x2"], target["y2"]
    return {
        **target,
        "center": {"x": (x1 + x2) / 2.0, "y": (y1 + y2) / 2.0},
    }


def hit_test_target(targets: list[dict[str, Any]], x: float, y: float) -> str | None:
    """Return the id of the first target containing canvas coordinate (x, y)."""
    for target in targets:
        if target["x1"] <= x <= target["x2"] and target["y1"] <= y <= target["y2"]:
            return str(target["id"])
    return None


def _write_oracle(oracle_out: str | None, payload: dict[str, Any]) -> None:
    if not oracle_out:
        return
    payload["updated_at"] = time.time()
    parent = os.path.dirname(os.path.abspath(oracle_out))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(oracle_out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)


def run_canvas_fixture(
    oracle_out: str | None = None,
    auto_close_sec: float | None = None,
) -> dict[str, Any]:
    """Run the zero-UIA single-Canvas fixture and return oracle/events payload."""
    import tkinter as tk

    root = tk.Tk()
    root.title("Ghost Hands Zero-UIA Canvas")
    canvas = tk.Canvas(root, width=520, height=340, bg="#ffffff", highlightthickness=0)
    canvas.pack(fill="both", expand=True)

    targets = [_target_with_center(t) for t in DEFAULT_TARGETS]
    for t in targets:
        canvas.create_rectangle(
            t["x1"], t["y1"], t["x2"], t["y2"], fill=t["color"], outline="#222222", width=2
        )
        canvas.create_text(
            t["center"]["x"], t["center"]["y"], text=t["label"], fill="#ffffff"
        )

    payload: dict[str, Any] = {
        "fixture": "zero_uia_canvas",
        "uia_child_widget_count": 0,
        "canvas_targets": targets,
        "screen_targets": [],
        "events": {"clicks": [], "drags": []},
        "updated_at": time.time(),
    }

    active_drag: dict[str, Any] | None = None

    def update_screen_targets() -> None:
        root.update_idletasks()
        ox = canvas.winfo_rootx()
        oy = canvas.winfo_rooty()
        payload["screen_targets"] = [
            {
                **t,
                "x1": t["x1"] + ox,
                "y1": t["y1"] + oy,
                "x2": t["x2"] + ox,
                "y2": t["y2"] + oy,
                "center": {"x": t["center"]["x"] + ox, "y": t["center"]["y"] + oy},
            }
            for t in targets
        ]

    def on_press(event: Any) -> None:
        nonlocal active_drag
        hit = hit_test_target(targets, event.x, event.y)
        payload["events"]["clicks"].append(
            {"x": int(event.x), "y": int(event.y), "hit_target_id": hit, "ts": time.time()}
        )
        active_drag = {
            "start": {"x": int(event.x), "y": int(event.y)},
            "current": {"x": int(event.x), "y": int(event.y)},
            "end": None,
            "start_target_id": hit,
            "end_target_id": hit,
        }

    def on_motion(event: Any) -> None:
        if active_drag is not None:
            active_drag["current"] = {"x": int(event.x), "y": int(event.y)}

    def on_release(event: Any) -> None:
        nonlocal active_drag
        if active_drag is not None:
            hit = hit_test_target(targets, event.x, event.y)
            active_drag["current"] = {"x": int(event.x), "y": int(event.y)}
            active_drag["end"] = {"x": int(event.x), "y": int(event.y)}
            active_drag["end_target_id"] = hit
            payload["events"]["drags"].append(active_drag)
            active_drag = None
            _write_oracle(oracle_out, payload)

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_motion)
    canvas.bind("<ButtonRelease-1>", on_release)

    def on_close() -> None:
        update_screen_targets()
        _write_oracle(oracle_out, payload)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    update_screen_targets()
    _write_oracle(oracle_out, payload)

    if auto_close_sec is not None and auto_close_sec >= 0:
        root.after(int(auto_close_sec * 1000), on_close)

    root.mainloop()
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--oracle-out", default=None)
    parser.add_argument("--auto-close-sec", type=float, default=None)
    args = parser.parse_args(argv)
    run_canvas_fixture(oracle_out=args.oracle_out, auto_close_sec=args.auto_close_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
