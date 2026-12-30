"""Regression and Python-vs-Blood parity tests for B1-21 (#4541) schedule guard."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks.guards import GuardContext
from hooks.guards.schedule_guard import (
    _MIN_DAEMON_CRON_INTERVAL_MINUTES,
    POLLING_KEYWORDS,
    _is_bus_child_wait_schedule,
    check_bus_child_wait_schedule,
)

BLOOD_GUARDS_EXTENDED_PATH = REPO_ROOT / "fractalpus-native" / "hooks" / "guards_extended.blood"


def _make_ctx(level: str, args: dict[str, Any], payload: dict[str, Any] | None = None) -> GuardContext:
    return GuardContext(
        payload=payload or {},
        ws_root=REPO_ROOT,
        topo={},
        tool_name="schedule",
        args=args,
        harness="antigravity",
        level=level,
        velocity_tier="normal",
        forbid_edit_levels=set(),
        law_val="",
        l2_mode="strict",
        sniper_max_files=10,
    )


def _extract_blood_fn_body(source: str, fn_name: str) -> str:
    """Return the full text of a Blood function body delimited by balanced braces."""
    match = re.search(rf"\bfn\s+{re.escape(fn_name)}\s*\(", source)
    if match is None:
        raise AssertionError(f"Blood function `{fn_name}` not found in {BLOOD_GUARDS_EXTENDED_PATH}")

    brace_start = source.find("{", match.end())
    if brace_start == -1:
        raise AssertionError(f"Opening brace not found for Blood function `{fn_name}`")

    depth = 0
    in_str = False
    in_line_comment = False
    i = brace_start
    n = len(source)
    while i < n:
        ch = source[i]
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == '"':
            in_str = True
            i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[brace_start : i + 1]
        i += 1

    raise AssertionError(f"Closing brace not found for Blood function `{fn_name}`")


def _extract_blood_polling_keywords(source: str) -> list[str]:
    """Extract the `kws = [...]` string literals inside `ge_prompt_looks_like_polling`."""
    body = _extract_blood_fn_body(source, "ge_prompt_looks_like_polling")
    arr_match = re.search(r"\blet\s+kws\s*(?::[^=]+)?=\s*\[(.*?)\]", body, flags=re.DOTALL)
    if arr_match is None:
        raise AssertionError("`kws = [...]` array not found inside `ge_prompt_looks_like_polling`")
    return re.findall(r'"([^"]*)"', arr_match.group(1))


def _assert_denied(args: dict[str, Any], level: str = "L1") -> None:
    assert _is_bus_child_wait_schedule("schedule", args, {}) is True
    res = check_bus_child_wait_schedule(_make_ctx(level, args))
    assert isinstance(res, dict) and res.get("decision") == "deny"


def _assert_allowed(args: dict[str, Any], level: str = "L1") -> None:
    assert _is_bus_child_wait_schedule("schedule", args, {}) is False
    res = check_bus_child_wait_schedule(_make_ctx(level, args))
    assert res is None


@pytest.mark.parametrize("cron_expr", ["* * * * *", "*/1 * * * *"])
def test_one_minute_daemon_crons_with_polling_prompt_denied(cron_expr: str) -> None:
    _assert_denied(
        {
            "CronExpression": cron_expr,
            "IsDaemon": True,
            "Prompt": "read build progress every minute until completion",
        }
    )


@pytest.mark.parametrize(
    "cron_expr",
    [
        "*/2 * * * *",
        "*/3 * * * *",
        "*/4 * * * *",
        "0-5 * * * *",
        "0,2 * * * *",
        "0,4,30 * * * *",
        "58,2 * * * *",
    ],
)
def test_high_frequency_daemon_crons_denied_even_with_benign_prompt(cron_expr: str) -> None:
    _assert_denied(
        {
            "CronExpression": cron_expr,
            "IsDaemon": True,
            "Prompt": "daily memory hygiene",
        }
    )


@pytest.mark.parametrize(
    ("cron_expr", "prompt"),
    [
        ("* * * *", "daily memory hygiene"),
        ("0 3 * * * *", "daily memory hygiene"),
        ("not a cron", "daily memory hygiene"),
        ("60 3 * * *", "daily memory hygiene"),
        ("*/0 * * * *", "daily memory hygiene"),
        ("*/60 * * * *", "daily memory hygiene"),
        ("0 3 * * *", ""),
        ("0 3 * * *", "   "),
    ],
)
def test_invalid_daemon_crons_and_empty_prompts_denied(cron_expr: str, prompt: str) -> None:
    _assert_denied(
        {
            "CronExpression": cron_expr,
            "IsDaemon": True,
            "Prompt": prompt,
        }
    )


@pytest.mark.parametrize(
    "prompt",
    [
        "check build progress",
        "read build progress",
        "until completion",
        "until done",
        "until finished",
        "every minute",
        "fallback retry",
        "check l1_worker status",
    ],
)
def test_daily_daemon_cron_with_polling_prompts_denied(prompt: str) -> None:
    _assert_denied(
        {
            "CronExpression": "0 3 * * *",
            "IsDaemon": True,
            "Prompt": prompt,
        }
    )


@pytest.mark.parametrize(
    ("cron_expr", "prompt"),
    [
        ("0 9 * * *", "Generate daily digest summary"),
        ("0 3 * * *", "daily memory hygiene"),
        ("*/5 * * * *", "nightly maintenance"),
        ("*/10 * * * *", "periodic hygiene sweep"),
        ("*/15 * * * *", "Periodic cache pruning"),
        ("*/30 * * * *", "Archive completed artifacts"),
        ("0,30 * * * *", "Compact local metrics"),
        ("0 6 * * 1", "Weekly dependency audit report"),
    ],
)
def test_legitimate_standing_daemon_crons_allowed(cron_expr: str, prompt: str) -> None:
    _assert_allowed(
        {
            "CronExpression": cron_expr,
            "IsDaemon": True,
            "Prompt": prompt,
        }
    )


@pytest.mark.parametrize(
    "args",
    [
        {"CronExpression": "0 3 * * *", "IsDaemon": False, "Prompt": "daily memory hygiene"},
        {"DurationSeconds": 60, "Prompt": "daily memory hygiene"},
        {"TimerCondition": "any", "Prompt": "daily memory hygiene"},
        {},
    ],
)
def test_non_daemon_timers_and_empty_args_denied(args: dict[str, Any]) -> None:
    _assert_denied(args)


def test_blood_vs_python_polling_keywords_parity() -> None:
    blood_source = BLOOD_GUARDS_EXTENDED_PATH.read_text(encoding="utf-8")
    blood_kws = _extract_blood_polling_keywords(blood_source)
    assert set(blood_kws) == set(POLLING_KEYWORDS)


def test_blood_schedule_guard_enforces_cadence_non_empty_prompt_and_polling_check() -> None:
    blood_source = BLOOD_GUARDS_EXTENDED_PATH.read_text(encoding="utf-8")

    minute_body = _extract_blood_fn_body(blood_source, "ge_is_allowed_daemon_minute_field")
    cron_body = _extract_blood_fn_body(blood_source, "ge_is_valid_standing_daemon_cron")
    guard_body = _extract_blood_fn_body(blood_source, "ge_check_schedule_guard")

    # 5-minute minimum cadence enforced across Blood helpers and matching Python constant.
    assert _MIN_DAEMON_CRON_INTERVAL_MINUTES == 5
    assert "step < 5" in minute_body and "gap < 5" in minute_body
    assert "ge_is_allowed_daemon_minute_field" in cron_body
    assert "5" in cron_body

    # Main schedule guard validates cron, non-empty prompt, and polling keywords.
    assert "ge_is_valid_standing_daemon_cron" in guard_body
    assert "is_empty()" in guard_body
    assert "ge_prompt_looks_like_polling" in guard_body
