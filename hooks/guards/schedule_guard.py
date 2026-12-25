"""PreToolUse guard blocking coordinator schedule-polling loops for bus children."""

from __future__ import annotations

import re
from typing import Any

from . import GuardContext, register_guard
from ._responses import _deny_response


_BUS_CHILD_WAIT_SCHEDULE_RE = re.compile(
    r"(?:done\.json\b|bus\s+child|child\s+shift|org_bus|fractalpus\s+bus|launch-one|launch-sniper|"
    r"\b(?:fallback|merge|watch|bus|slot)\b|\bl[123]_[a-z0-9_]*|"
    r"(?:wait(?:ing)?|poll(?:ing)?|check(?:ing)?)\s+(?:for\s+)?(?:l[123]\b|child\b|children\b|shifts?\b|sniper\b|deliverable\.md))",
    re.IGNORECASE,
)


_BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON = (
    "Do not use blind schedule() timers to wait for bus children — use Rev 43 Push-First Comms v2 "
    "(native send_message / fractalpus bus send + singleton OS heartbeat_supervisor via "
    "`fractalpus autopilot start --background --subsystems heartbeat`) instead of polling timers."
)


def _is_bus_child_wait_schedule(
    tool_name: str | None,
    args: dict[str, Any],
    payload: dict[str, Any],
) -> bool:
    """Return True if `schedule` with DurationSeconds is used to wait on a bus child/DONE.json."""
    if str(tool_name or "").strip().lower() != "schedule":
        return False
    if args.get("CronExpression") or args.get("cron_expression"):
        return False
    dur = args.get("DurationSeconds")
    if dur is None:
        dur = args.get("duration_seconds")
    if dur is None:
        return False
    timer_cond = args.get("TimerCondition")
    if timer_cond is None:
        timer_cond = args.get("timer_condition")
    if isinstance(timer_cond, str) and timer_cond.strip():
        return True
    parts: list[str] = []
    for key in ("Prompt", "prompt"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    for key in ("prompt", "context"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    text = " ".join(parts)
    if not text:
        return False
    return bool(_BUS_CHILD_WAIT_SCHEDULE_RE.search(text))


@register_guard(priority=10, phases=("PreToolUse",))
def check_bus_child_wait_schedule(ctx: GuardContext) -> dict[str, Any] | None:
    if ctx.level in ("L0", "L1", "L2") and _is_bus_child_wait_schedule(
        ctx.tool_name or "", ctx.args, ctx.payload
    ):
        return _deny_response(_BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON, ctx.harness)
    return None
