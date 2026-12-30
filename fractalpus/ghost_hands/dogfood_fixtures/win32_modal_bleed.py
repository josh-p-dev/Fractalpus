"""Dual concurrent tkinter windows and optional Win32 modal bleed canary."""

from __future__ import annotations

import argparse
import ctypes
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

__all__ = ["build_modal_bleed_spec", "run_modal_bleed", "main"]


def _emit_ghost_hands_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.dogfood_fixtures.win32_modal_bleed"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def build_modal_bleed_spec(mode: str = "dual") -> dict[str, Any]:
    """Build deterministic modal bleed fixture spec without launching Tk."""
    if mode not in ("dual", "modal"):
        _emit_ghost_hands_decision_effect(
            action="build_modal_bleed_spec",
            consumer_id="ghost_hands.dogfood_fixtures_consumer",
            activation_mechanism="win32_modal_bleed.build_modal_bleed_spec",
            before=f"mode:{mode!r}:unvalidated",
            after="rejected:invalid_mode",
            receipt_id="modal_bleed_spec:invalid_mode",
            effective=False,
            detail={"mode": str(mode), "reason": "invalid_mode"},
        )
        raise ValueError(f"Unsupported modal bleed mode: {mode!r}; expected 'dual' or 'modal'")

    spec: dict[str, Any] = {
        "fixture": "win32_modal_bleed",
        "mode": mode,
        "modal_enabled": mode == "modal",
        "modal_dialog_class": "#32770" if mode == "modal" else None,
        "modal_title": "Ghost Hands Modal Canary" if mode == "modal" else None,
        "windows": [
            {
                "id": "window_a",
                "title": "Bleed Canary - Window A",
                "geometry": "320x200+60+60",
                "role": "target",
            },
            {
                "id": "window_b",
                "title": "Bleed Canary - Window B",
                "geometry": "320x200+420+60",
                "role": "bleed_canary",
            },
        ],
    }
    _emit_ghost_hands_decision_effect(
        action="build_modal_bleed_spec",
        consumer_id="ghost_hands.dogfood_fixtures_consumer",
        activation_mechanism="win32_modal_bleed.build_modal_bleed_spec",
        before=f"mode:{mode}:unvalidated",
        after=f"modal_bleed_spec:{mode}:windows=2",
        receipt_id=f"modal_bleed_spec:{mode}",
        effective=True,
        detail={"mode": mode, "modal_enabled": mode == "modal", "window_count": 2},
    )
    return spec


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
    spec = build_modal_bleed_spec(mode)

    try:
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
    except Exception as exc:
        _emit_ghost_hands_decision_effect(
            action="run_modal_bleed",
            consumer_id="ghost_hands.dogfood_fixtures_consumer",
            activation_mechanism="win32_modal_bleed.run_modal_bleed",
            before=f"mode:{mode}:starting",
            after=f"mode:{mode}:failed",
            receipt_id=f"run_modal_bleed:{mode}:failed",
            effective=False,
            crash_count=1,
            detail={"mode": mode, "reason": type(exc).__name__},
        )
        raise

    _emit_ghost_hands_decision_effect(
        action="run_modal_bleed",
        consumer_id="ghost_hands.dogfood_fixtures_consumer",
        activation_mechanism="win32_modal_bleed.run_modal_bleed",
        before=f"mode:{mode}:starting",
        after=f"mode:{mode}:completed",
        receipt_id=f"run_modal_bleed:{mode}",
        effective=True,
        detail={"mode": mode, "window_count": len(spec["windows"])},
    )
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
