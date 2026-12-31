"""PreInvocation guard delivering portfolio pulse, compaction reminders, and L2 nudges."""

from __future__ import annotations

from typing import Any

from . import GuardContext, register_guard
from ._context import _hook_envelope, _load_hook_helper
from ._responses import (
    _advisory_response,
    _build_l2_pending_nudge,
    _build_l2_pre_invocation_reminder,
    _build_pre_invocation_pulse,
    build_guard_message,
)
from ._roles import _is_post_compaction
from ._state import _modify_l2_state
from .portfolio_pulse import _count_active_shifts, evaluate_portfolio_pulse
from .topology_ceiling import _is_strict_org_bus_law


_SATURATION_PROFILES: frozenset[str] = frozenset({"high", "ultra-aggro", "ultra_aggro"})


def _resolve_autonomy_profile(payload: dict[str, Any], cfg: dict[str, Any] | None) -> str:
    raw = payload.get("autonomy_profile")
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    if isinstance(cfg, dict):
        top = cfg.get("autonomy_profile")
        if isinstance(top, str) and top.strip():
            return top.strip().lower()
        autonomy = cfg.get("autonomy")
        if isinstance(autonomy, dict):
            nested = autonomy.get("profile")
            if isinstance(nested, str) and nested.strip():
                return nested.strip().lower()
    return ""


def _resolve_active_worker_lanes(
    payload: dict[str, Any],
    ws_root: Any,
    cfg: dict[str, Any] | None,
) -> int:
    raw = payload.get("active_worker_lanes")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if ws_root is not None:
        try:
            return _count_active_shifts(ws_root, cfg=cfg)
        except (ImportError, OSError, RuntimeError, TypeError, ValueError, AttributeError):
            return 0
    return 0


def _has_hollow_waiting_reply(payload: dict[str, Any]) -> bool:
    for key in ("last_assistant_message", "last_reply"):
        val = payload.get(key)
        if isinstance(val, str) and "waiting reactively" in val.lower():
            return True
    recent = payload.get("recent_messages")
    if isinstance(recent, list):
        for item in recent[-5:]:
            text = ""
            if isinstance(item, str):
                text = item
            elif isinstance(item, dict):
                text = str(item.get("content") or item.get("text") or item.get("message") or "")
            if "waiting reactively" in text.lower():
                return True
    return False


def _build_l0_reactive_nudges(
    payload: dict[str, Any],
    ws_root: Any,
    cfg: dict[str, Any] | None,
) -> list[str]:
    nudges: list[str] = []
    profile = _resolve_autonomy_profile(payload, cfg)
    if profile in _SATURATION_PROFILES:
        active_lanes = _resolve_active_worker_lanes(payload, ws_root, cfg)
        if active_lanes <= 1:
            nudges.append(
                f"[ANTI-SERIAL-IDLENESS] autonomy_profile={profile} with active_worker_lanes={active_lanes}. "
                "Fan out in parallel across disjoint milestones and compute pools instead of idling serially."
            )
    if _has_hollow_waiting_reply(payload):
        nudges.append(
            "[ANTI-REPEAT] Hollow 'Waiting reactively.' status-bot replies are banned. "
            "Either dispatch batched parallel fan-out or emit a plain-English summary with concrete receipts."
        )
    return nudges


def _get_live_zone(payload: dict[str, Any]) -> tuple[str, str]:
    """Read live staleness zone and concise reason via sibling shift_staleness_guard (UNKNOWN on failure)."""
    try:
        mod = _load_hook_helper("shift_staleness_guard")
        fn = getattr(mod, "get_live_staleness_status", None)
        if not callable(fn):
            return "UNKNOWN", ""
        zone, reasons = fn(payload)
        norm_zone = str(zone or "unknown").strip().upper()
        if norm_zone not in ("GREEN", "YELLOW", "RED"):
            norm_zone = "UNKNOWN"
        if isinstance(reasons, (list, tuple)):
            reason_str = ", ".join(str(r).strip() for r in reasons if str(r).strip())
        else:
            reason_str = str(reasons or "").strip()
        return norm_zone, reason_str
    except (ImportError, OSError, RuntimeError, TypeError, ValueError, AttributeError):
        return "UNKNOWN", ""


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
    l0_nudges: list[str] = _build_l0_reactive_nudges(payload, ws_root, getattr(ctx, "cfg", None)) if level == "L0" else []
    if (level in ctx.forbid_edit_levels or _is_strict_org_bus_law(ctx.law_val)) and (inv_num == 0 or post_compact):
        pulse_msg = ""
        if ws_root is not None:
            pulse = evaluate_portfolio_pulse(ws_root)
            pulse_msg = str(pulse.get("message") or "").strip()
        live_zone, live_reason = _get_live_zone(payload)
        if post_compact:
            msg = build_guard_message(level, "reminder", level, topo)
            if live_zone != "GREEN":
                msg = (
                    f"{_build_pre_invocation_pulse(level, sniper_max_files=sniper_max_files, zone=live_zone, zone_reason=live_reason)}\n"
                    f"{msg}"
                )
            if pulse_msg:
                msg = f"{msg}\n{pulse_msg}"
        else:
            msg = _build_pre_invocation_pulse(
                level,
                pulse_msg,
                sniper_max_files=sniper_max_files,
                zone=live_zone,
                zone_reason=live_reason,
            )
        if l0_nudges:
            msg = f"{msg}\n" + "\n".join(l0_nudges)
        return _advisory_response(
            msg,
            harness,
            event_type=_hook_envelope.EventType.PRE_INVOCATION,
        )

    if l0_nudges:
        return _advisory_response(
            "\n".join(l0_nudges),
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
                live_zone, live_reason = _get_live_zone(payload)
                header = _build_l2_pre_invocation_reminder(topo)
                if live_zone != "GREEN":
                    header = (
                        f"{_build_pre_invocation_pulse('L2', sniper_max_files=sniper_max_files, zone=live_zone, zone_reason=live_reason)}\n"
                        f"{header}"
                    )
                nudge_msg = f"{header}\n{nudge_msg}"
            return _advisory_response(
                nudge_msg,
                harness,
                event_type=_hook_envelope.EventType.PRE_INVOCATION,
            )
        if post_compact:
            live_zone, live_reason = _get_live_zone(payload)
            msg = _build_l2_pre_invocation_reminder(topo)
            if live_zone != "GREEN":
                msg = (
                    f"{_build_pre_invocation_pulse('L2', sniper_max_files=sniper_max_files, zone=live_zone, zone_reason=live_reason)}\n"
                    f"{msg}"
                )
            return _advisory_response(
                msg,
                harness,
                event_type=_hook_envelope.EventType.PRE_INVOCATION,
            )
        if inv_num == 0:
            live_zone, live_reason = _get_live_zone(payload)
            return _advisory_response(
                _build_pre_invocation_pulse(
                    "L2",
                    sniper_max_files=sniper_max_files,
                    zone=live_zone,
                    zone_reason=live_reason,
                ),
                harness,
                event_type=_hook_envelope.EventType.PRE_INVOCATION,
            )
    return {}
