"""Classic tkinter multi-field form fixture for Ghost Hands dogfooding."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

__all__ = ["build_default_state", "run_form_grid", "main"]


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
    organ_id = "fractalpus.ghost_hands.dogfood_fixtures.tk_form_grid"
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


def build_default_state(title: str) -> dict[str, Any]:
    """Create the initial recorded state structure."""
    state = {
        "fixture": "tk_form_grid",
        "title": title,
        "events": {
            "clicks": [],
            "keys": [],
            "chords": [],
            "text_changes": [],
            "focus": [],
            "context_menu": [],
        },
        "fields": {},
        "updated_at": time.time(),
    }
    if isinstance(title, str) and title.strip():
        clean_title = title.strip()
        _emit_ghost_hands_decision_effect(
            action="build_default_state",
            consumer_id="ghost_hands.dogfood_native_gui_consumer",
            activation_mechanism="tk_form_grid.build_default_state",
            before="state:uninitialized",
            after=f"state:initialized:{clean_title}",
            receipt_id="tk_form_grid:default_state",
            effective=True,
            detail={"fixture_name": "tk_form_grid", "title": clean_title},
        )
    else:
        _emit_ghost_hands_decision_effect(
            action="build_default_state",
            consumer_id="ghost_hands.dogfood_native_gui_consumer",
            activation_mechanism="tk_form_grid.build_default_state",
            before="state:uninitialized",
            after="state:empty_title",
            receipt_id="tk_form_grid:empty_title",
            effective=False,
            detail={"fixture_name": "tk_form_grid", "reason": "empty_title"},
        )
    return state


def _write_state(state_out: str | None, state: dict[str, Any]) -> None:
    if not state_out:
        return
    state["updated_at"] = time.time()
    parent = os.path.dirname(os.path.abspath(state_out))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(state_out, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, ensure_ascii=False)


def run_form_grid(
    title: str = "Ghost Hands Tk Form Grid",
    state_out: str | None = None,
    auto_close_sec: float | None = None,
) -> dict[str, Any]:
    """Run the interactive tkinter form grid and return recorded state."""
    try:
        import tkinter as tk
        from tkinter import ttk

        state = build_default_state(title)
        root = tk.Tk()
        root.title(title)
        root.geometry("540x420")

        entry_var = tk.StringVar(value="")
        combo_var = tk.StringVar(value="alpha")
        check_var = tk.BooleanVar(value=False)
        radio_var = tk.StringVar(value="opt_1")

        def snapshot_fields() -> dict[str, Any]:
            selection = [listbox.get(i) for i in listbox.curselection()]
            return {
                "entry": entry_var.get(),
                "combobox": combo_var.get(),
                "checkbutton": bool(check_var.get()),
                "radiobutton": radio_var.get(),
                "listbox_selection": selection,
            }

        def persist() -> None:
            state["fields"] = snapshot_fields()
            _write_state(state_out, state)

        def widget_name(widget: Any) -> str:
            try:
                return str(widget.winfo_name())
            except Exception:
                return type(widget).__name__

        def on_click(event: Any) -> None:
            state["events"]["clicks"].append(
                {
                    "x": int(getattr(event, "x", 0)),
                    "y": int(getattr(event, "y", 0)),
                    "x_root": int(getattr(event, "x_root", 0)),
                    "y_root": int(getattr(event, "y_root", 0)),
                    "button": int(getattr(event, "num", 0)),
                    "widget": widget_name(getattr(event, "widget", root)),
                    "ts": time.time(),
                }
            )

        def on_key(event: Any) -> None:
            keysym = str(getattr(event, "keysym", ""))
            char = str(getattr(event, "char", ""))
            mod_state = int(getattr(event, "state", 0))
            entry = {
                "keysym": keysym,
                "char": char,
                "state": mod_state,
                "widget": widget_name(getattr(event, "widget", root)),
                "ts": time.time(),
            }
            state["events"]["keys"].append(entry)
            # Control (0x4) or Alt (0x8) or Shift+Tab chord tracking
            is_ctrl = bool(mod_state & 0x4)
            is_alt = bool(mod_state & 0x8)
            if is_ctrl or is_alt or keysym in {"ISO_Left_Tab", "Tab"}:
                mods = []
                if is_ctrl:
                    mods.append("Ctrl")
                if is_alt:
                    mods.append("Alt")
                if mod_state & 0x1:
                    mods.append("Shift")
                chord = "+".join([*mods, keysym]) if mods else keysym
                state["events"]["chords"].append({"chord": chord, "ts": entry["ts"]})

        def on_focus_in(event: Any) -> None:
            state["events"]["focus"].append(
                {
                    "type": "FocusIn",
                    "widget": widget_name(getattr(event, "widget", root)),
                    "ts": time.time(),
                }
            )

        def on_text_change(*_args: Any) -> None:
            state["events"]["text_changes"].append(
                {"field": "entry", "value": entry_var.get(), "ts": time.time()}
            )

        entry_var.trace_add("write", on_text_change)

        frame = tk.Frame(root, padx=12, pady=12)
        frame.pack(fill="both", expand=True)

        tk.Label(frame, text="Text Entry:").grid(row=0, column=0, sticky="w", pady=4)
        entry = tk.Entry(frame, textvariable=entry_var, width=32, name="form_entry")
        entry.grid(row=0, column=1, sticky="ew", pady=4)

        tk.Label(frame, text="Combobox:").grid(row=1, column=0, sticky="w", pady=4)
        combo = ttk.Combobox(
            frame,
            textvariable=combo_var,
            values=("alpha", "beta", "gamma", "delta"),
            state="readonly",
            name="form_combo",
        )
        combo.grid(row=1, column=1, sticky="ew", pady=4)

        check = tk.Checkbutton(
            frame, text="Enable option", variable=check_var, name="form_check"
        )
        check.grid(row=2, column=0, columnspan=2, sticky="w", pady=4)

        radio_frame = tk.LabelFrame(frame, text="Mode", padx=6, pady=4)
        radio_frame.grid(row=3, column=0, columnspan=2, sticky="ew", pady=4)
        for idx, val in enumerate(("opt_1", "opt_2", "opt_3")):
            rb = tk.Radiobutton(
                radio_frame,
                text=f"Option {idx + 1}",
                variable=radio_var,
                value=val,
                name=f"form_radio_{idx + 1}",
            )
            rb.pack(side="left", padx=6)

        tk.Label(frame, text="Grid Listbox:").grid(row=4, column=0, sticky="nw", pady=4)
        listbox = tk.Listbox(frame, height=6, selectmode=tk.MULTIPLE, name="form_listbox")
        for row in range(1, 7):
            listbox.insert(tk.END, f"row-{row}")
        listbox.grid(row=4, column=1, sticky="nsew", pady=4)

        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(4, weight=1)

        ctx_menu = tk.Menu(root, tearoff=0)
        for label in ("Copy", "Paste", "Clear Entry", "Snapshot"):
            def _make_cmd(lbl: str) -> Any:
                def _cmd() -> None:
                    state["events"]["context_menu"].append({"action": lbl, "ts": time.time()})
                    if lbl == "Clear Entry":
                        entry_var.set("")
                    elif lbl == "Snapshot":
                        persist()
                return _cmd

            ctx_menu.add_command(label=label, command=_make_cmd(label))

        def on_right_click(event: Any) -> None:
            on_click(event)
            try:
                ctx_menu.tk_popup(event.x_root, event.y_root)
            finally:
                ctx_menu.grab_release()

        root.bind_all("<Button-1>", on_click, add="+")
        root.bind_all("<Button-2>", on_click, add="+")
        root.bind_all("<Button-3>", on_right_click, add="+")
        root.bind_all("<KeyPress>", on_key, add="+")
        root.bind_all("<FocusIn>", on_focus_in, add="+")

        def on_close() -> None:
            persist()
            root.destroy()

        root.protocol("WM_DELETE_WINDOW", on_close)

        if auto_close_sec is not None and auto_close_sec >= 0:
            root.after(int(auto_close_sec * 1000), on_close)

        persist()
        root.mainloop()
    except Exception as exc:
        _emit_ghost_hands_decision_effect(
            action="run_form_grid",
            consumer_id="ghost_hands.dogfood_native_gui_consumer",
            activation_mechanism="tk_form_grid.run_form_grid",
            before="form_grid:starting",
            after="form_grid:failed",
            receipt_id="tk_form_grid:run:failed",
            effective=False,
            crash_count=1,
            detail={"fixture_name": "tk_form_grid", "reason": type(exc).__name__},
        )
        raise
    _emit_ghost_hands_decision_effect(
        action="run_form_grid",
        consumer_id="ghost_hands.dogfood_native_gui_consumer",
        activation_mechanism="tk_form_grid.run_form_grid",
        before="form_grid:starting",
        after="form_grid:completed",
        receipt_id="tk_form_grid:run",
        effective=True,
        detail={"fixture_name": "tk_form_grid"},
    )
    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--title", default="Ghost Hands Tk Form Grid")
    parser.add_argument("--state-out", default=None)
    parser.add_argument("--auto-close-sec", type=float, default=None)
    args = parser.parse_args(argv)
    run_form_grid(
        title=args.title,
        state_out=args.state_out,
        auto_close_sec=args.auto_close_sec,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
