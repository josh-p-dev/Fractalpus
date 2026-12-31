"""PreToolUse guard hard-blocking agent schedule() polling/wait timers."""

from __future__ import annotations

import re
from typing import Any

from . import GuardContext, register_guard
from ._responses import _deny_response

_MIN_DAEMON_CRON_INTERVAL_MINUTES = 5
_MIN_ONESHOT_WATCHDOG_SECONDS = 180

# Canonical polling keyword / phrase list kept in exact parity with
# `fractalpus-native/hooks/guards_extended.blood::ge_prompt_looks_like_polling`.
POLLING_KEYWORDS: tuple[str, ...] = (
    "done.json",
    "bus child",
    "child shift",
    "org_bus",
    "fractalpus bus",
    "launch-one",
    "launch-sniper",
    "gh run watch",
    "deliverable.md",
    "l1_",
    "l2_",
    "l3_",
    "check build progress",
    "read build progress",
    "build progress",
    "until completion",
    "until done",
    "until finished",
    "every minute",
    "fallback",
    "merge",
    "watch",
    "bus",
    "slot",
    "poll",
    "polling",
    "ci",
    "status",
    "release",
    "check",
    "checking",
    "wait",
    "waiting",
    "progress",
)


def _compile_polling_pattern(keywords: tuple[str, ...]) -> re.Pattern[str]:
    parts: list[str] = []
    for kw in keywords:
        if kw.endswith("_"):
            parts.append(rf"\b{re.escape(kw)}[a-z0-9_]*")
        elif "." in kw or "_" in kw:
            parts.append(re.escape(kw))
        elif " " in kw:
            parts.append(r"\b" + r"\s+".join(re.escape(tok) for tok in kw.split()) + r"\b")
        else:
            parts.append(rf"\b{re.escape(kw)}\b")
    return re.compile("(?:" + "|".join(parts) + ")", re.IGNORECASE)


_BUS_CHILD_WAIT_SCHEDULE_RE = _compile_polling_pattern(POLLING_KEYWORDS)


_BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON = (
    "Do not use blind schedule() timers or high-frequency/polling crons to wait for bus children or poll progress — "
    "use Rev 43 Push-First Comms v2 (native send_message / fractalpus bus send + singleton OS heartbeat_supervisor "
    "via `fractalpus autopilot start --background --subsystems heartbeat`) instead of polling timers. "
    f"Standing IsDaemon=True crons require a valid 5-field schedule with cadence >= {_MIN_DAEMON_CRON_INTERVAL_MINUTES} "
    "minutes and a non-empty non-polling Prompt."
    " Fix (1 line): end your turn with zero polling tasks for reactive send_message wakeup, or ensure the singleton watchdog runs via `fractalpus autopilot start --background --subsystems heartbeat`."
)


def _is_valid_cron_field(field: str) -> bool:
    """Return True if a non-minute cron field uses valid cron syntax (no `*/0`, negative steps, or malformed ranges)."""
    if not field:
        return False
    for item in field.split(","):
        tok = item.strip()
        if not tok:
            return False
        base = tok
        if "/" in tok:
            parts = tok.split("/")
            if len(parts) != 2 or not parts[1].isdigit() or int(parts[1]) <= 0:
                return False
            base = parts[0]
            if not base:
                return False
        if base == "*":
            continue
        if "-" in base:
            rparts = base.split("-")
            if len(rparts) != 2 or not rparts[0].isdigit() or not rparts[1].isdigit():
                return False
            if int(rparts[0]) > int(rparts[1]):
                return False
            continue
        if not base.isdigit():
            return False
    return True


def _is_allowed_daemon_minute_field(minute: str, min_interval: int = _MIN_DAEMON_CRON_INTERVAL_MINUTES) -> bool:
    """Return True only if the cron minute field enforces at least `min_interval` minutes between runs."""
    m = minute.strip()
    if not m or m == "*":
        return False

    values: list[int] = []
    for item in m.split(","):
        tok = item.strip()
        if not tok:
            return False
        if "/" in tok:
            parts = tok.split("/")
            if len(parts) != 2 or not parts[1].isdigit():
                return False
            step = int(parts[1])
            if step < min_interval or step > 59:
                return False
            base = parts[0]
            if base == "*":
                continue
            if "-" in base:
                rparts = base.split("-")
                if len(rparts) != 2 or not rparts[0].isdigit() or not rparts[1].isdigit():
                    return False
                lo, hi = int(rparts[0]), int(rparts[1])
                if not (0 <= lo <= hi <= 59):
                    return False
                continue
            if base.isdigit():
                val = int(base)
                if not (0 <= val <= 59):
                    return False
                continue
            return False
        if "-" in tok or "*" in tok:
            return False
        if not tok.isdigit():
            return False
        val = int(tok)
        if not (0 <= val <= 59):
            return False
        values.append(val)

    if len(values) > 1:
        uniq = sorted(set(values))
        if len(uniq) > 1:
            for idx in range(len(uniq) - 1):
                if uniq[idx + 1] - uniq[idx] < min_interval:
                    return False
            wrap_gap = (60 - uniq[-1]) + uniq[0]
            if wrap_gap < min_interval:
                return False
    return True


def _is_valid_standing_daemon_cron(cron_expr: str) -> bool:
    """Return True if `cron_expr` is a valid 5-field cron with >= 5-minute cadence."""
    fields = cron_expr.strip().split()
    if len(fields) != 5:
        return False
    minute, hour, dom, month, dow = fields
    if not _is_allowed_daemon_minute_field(minute):
        return False
    return all(_is_valid_cron_field(f) for f in (hour, dom, month, dow))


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


def _is_allowed_oneshot_watchdog(args: dict[str, Any]) -> bool:
    """Return True only for one-shot watchdogs with TimerCondition='any' and DurationSeconds >= 180."""
    _, cron_val = _get_arg_ci(args, "CronExpression", "cron_expression")
    if isinstance(cron_val, str) and cron_val.strip():
        return False
    if cron_val is not None and not isinstance(cron_val, str):
        return False

    _, daemon_val = _get_arg_ci(args, "IsDaemon", "is_daemon")
    if daemon_val is True:
        return False

    found_cond, cond_val = _get_arg_ci(args, "TimerCondition", "timer_condition")
    if not found_cond or not isinstance(cond_val, str) or cond_val.strip().lower() != "any":
        return False

    found_dur, dur_val = _get_arg_ci(args, "DurationSeconds", "duration_seconds")
    if not found_dur or dur_val is None or isinstance(dur_val, bool):
        return False
    try:
        duration_sec = float(dur_val)
    except (TypeError, ValueError):
        return False
    return duration_sec >= _MIN_ONESHOT_WATCHDOG_SECONDS


def _is_bus_child_wait_schedule(
    tool_name: str | None,
    args: dict[str, Any],
    payload: dict[str, Any],
) -> bool:
    """Return True if `schedule` should be blocked (polling/short timers, non-daemon/high-frequency/polling crons, missing prompt, or empty args)."""
    if str(tool_name or "").strip().lower() != "schedule":
        return False
    if not isinstance(args, dict) or not args:
        return True
    if _has_duration_arg(args) or _has_timer_condition_arg(args):
        return not _is_allowed_oneshot_watchdog(args)

    _, cron_val = _get_arg_ci(args, "CronExpression", "cron_expression")
    cron_expr = cron_val.strip() if isinstance(cron_val, str) else ""
    if not cron_expr:
        return True

    _, daemon_val = _get_arg_ci(args, "IsDaemon", "is_daemon")
    is_daemon = daemon_val is True
    if not is_daemon:
        return True

    if not _is_valid_standing_daemon_cron(cron_expr):
        return True

    _, prompt_val = _get_arg_ci(args, "Prompt", "prompt")
    prompt_txt = prompt_val.strip() if isinstance(prompt_val, str) else ""
    if not prompt_txt:
        return True

    parts: list[str] = [prompt_txt]
    if isinstance(payload, dict):
        for key in ("prompt", "context"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val)
    text = " ".join(parts)
    return bool(_BUS_CHILD_WAIT_SCHEDULE_RE.search(text))


@register_guard(priority=10, phases=("PreToolUse",))
def check_bus_child_wait_schedule(ctx: GuardContext) -> dict[str, Any] | None:
    if _is_bus_child_wait_schedule(ctx.tool_name or "", ctx.args, ctx.payload):
        return _deny_response(_BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON, ctx.harness)
    return None
