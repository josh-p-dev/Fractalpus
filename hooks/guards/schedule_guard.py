"""PreToolUse guard hard-blocking agent schedule() polling/wait timers."""

from __future__ import annotations

import re
from typing import Any

from . import GuardContext, register_guard
from ._responses import _deny_response

_BUS_CHILD_WAIT_SCHEDULE_RE = re.compile(
    r"(?:done\.json\b|bus\s+child|child\s+shift|org_bus|fractalpus\s+bus|launch-one|launch-sniper|"
    r"\b(?:fallback|merge|watch|bus|slot|poll|polling|ci|status|release|check|checking|wait|waiting)\b|"
    r"\bl[123]_[a-z0-9_]*|"
    r"(?:wait(?:ing)?|poll(?:ing)?|check(?:ing)?)\s+(?:for\s+)?(?:l[123]\b|child\b|children\b|shifts?\b|sniper\b|deliverable\.md)|"
    r"deliverable\.md\b|gh\s+run\s+watch\b)",
    re.IGNORECASE,
)


_BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON = (
    "Do not use blind schedule() timers to wait for bus children — use Rev 43 Push-First Comms v2 "
    "(native send_message / fractalpus bus send + singleton OS heartbeat_supervisor via "
    "`fractalpus autopilot start --background --subsystems heartbeat`) instead of polling timers."
)


def _get_arg_ci(args: dict[str, Any], *names: str) -> tuple[bool, Any]:
    """Look up an argument by exact name first, then case-insensitively."""
    for name in names:
        if name in args:
            return True, args[name]
    lowered = {name.lower() for name in names}
    for key, val in args.items():
        if isinstance(key, str) and key.lower() in lowered:
            return True, val
    return False, None


def _has_duration_arg(args: dict[str, Any]) -> bool:
    """Return True if DurationSeconds/duration_seconds is present (int, float, or non-empty str, including 0)."""
    found, val = _get_arg_ci(args, "DurationSeconds", "duration_seconds")
    if not found or val is None:
        return False
    if isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return True
    if isinstance(val, str):
        return bool(val.strip())
    return True


def _has_timer_condition_arg(args: dict[str, Any]) -> bool:
    """Return True if TimerCondition/timer_condition is present and non-empty."""
    found, val = _get_arg_ci(args, "TimerCondition", "timer_condition")
    if not found or val is None:
        return False
    if isinstance(val, str):
        return bool(val.strip())
    return True


def _is_bus_child_wait_schedule(
    tool_name: str | None,
    args: dict[str, Any],
    payload: dict[str, Any],
) -> bool:
    """Return True if `schedule` should be blocked (all DurationSeconds/TimerCondition timers, non-daemon/polling crons, or empty args)."""
    if str(tool_name or "").strip().lower() != "schedule":
        return False
    if not isinstance(args, dict) or not args:
        return True
    if _has_duration_arg(args) or _has_timer_condition_arg(args):
        return True

    _, cron_val = _get_arg_ci(args, "CronExpression", "cron_expression")
    cron_expr = cron_val.strip() if isinstance(cron_val, str) else ""
    if not cron_expr:
        return True

    _, daemon_val = _get_arg_ci(args, "IsDaemon", "is_daemon")
    is_daemon = daemon_val is True
    if not is_daemon:
        return True

    parts: list[str] = []
    for key in ("Prompt", "prompt"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    if isinstance(payload, dict):
        for key in ("prompt", "context"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val)
    text = " ".join(parts)
    return bool(text and _BUS_CHILD_WAIT_SCHEDULE_RE.search(text))


@register_guard(priority=10, phases=("PreToolUse",))
def check_bus_child_wait_schedule(ctx: GuardContext) -> dict[str, Any] | None:
    if _is_bus_child_wait_schedule(ctx.tool_name or "", ctx.args, ctx.payload):
        return _deny_response(_BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON, ctx.harness)
    return None
