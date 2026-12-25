"""PreInvocation guard delivering portfolio pulse, compaction reminders, and L2 nudges."""

from __future__ import annotations

from typing import Any

from . import GuardContext, register_guard
from ._context import _hook_envelope
from ._responses import (
    _advisory_response,
    _build_l2_pending_nudge,
    _build_l2_pre_invocation_reminder,
    _build_pre_invocation_pulse,
    build_guard_message,
)
from ._roles import _is_post_compaction
from ._state import _modify_l2_state
from .portfolio_pulse import evaluate_portfolio_pulse
from .topology_ceiling import _is_strict_org_bus_law


@register_guard(priority=10, phases=("PreInvocation",))
def check_pre_invocation(ctx: GuardContext) -> dict[str, Any] | None:
    payload = ctx.payload
    topo = ctx.topo
    level = ctx.level
    ws_root = ctx.ws_root
    harness = ctx.harness
    sniper_max_files = ctx.sniper_max_files

    inv_num = int(payload.get("invocationNum") or 0)
    post_compact = _is_post_compaction(payload)
    if (level in ctx.forbid_edit_levels or _is_strict_org_bus_law(ctx.law_val)) and (inv_num == 0 or post_compact):
        pulse_msg = ""
        if ws_root is not None:
            pulse = evaluate_portfolio_pulse(ws_root)
            pulse_msg = str(pulse.get("message") or "").strip()
        if post_compact:
            msg = build_guard_message(level, "reminder", level, topo)
            if pulse_msg:
                msg = f"{msg}\n{pulse_msg}"
        else:
            msg = _build_pre_invocation_pulse(level, pulse_msg, sniper_max_files=sniper_max_files)
        return _advisory_response(
            msg,
            harness,
            event_type=_hook_envelope.EventType.PRE_INVOCATION,
        )

    if level == "L2" and topo.get("l2_enforce_mode", "nudge") != "off":
        def _consume_nudge(st: dict[str, Any]) -> tuple[bool, str | None]:
            if st.get("pending_nudge"):
                nudge = _build_l2_pending_nudge(st, topo)
                st["pending_nudge"] = False
                return True, nudge
            return False, None

        _, nudge_msg = _modify_l2_state(payload, _consume_nudge)
        if nudge_msg is not None:
            if inv_num == 0 or post_compact:
                nudge_msg = f"{_build_l2_pre_invocation_reminder(topo)}\n{nudge_msg}"
            return _advisory_response(
                nudge_msg,
                harness,
                event_type=_hook_envelope.EventType.PRE_INVOCATION,
            )
        if post_compact:
            return _advisory_response(
                _build_l2_pre_invocation_reminder(topo),
                harness,
                event_type=_hook_envelope.EventType.PRE_INVOCATION,
            )
        if inv_num == 0:
            return _advisory_response(
                _build_pre_invocation_pulse("L2", sniper_max_files=sniper_max_files),
                harness,
                event_type=_hook_envelope.EventType.PRE_INVOCATION,
            )
    return {}
