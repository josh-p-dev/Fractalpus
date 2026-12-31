"""Unit tests for contract_lock and schedule_guard precision hardening (HG-2 #5831)."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks.guards import GuardContext
from hooks.guards.contract_lock import (
    _check_contract_lock,
    _normalize_contract_rel,
    _parse_contract_sha256,
    _token_matches_target,
)
from hooks.guards.schedule_guard import (
    _is_bus_child_wait_schedule,
    check_bus_child_wait_schedule,
)

FAKE_HASH = "a" * 64


def _future_iso(hours: int = 1) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def _past_iso(hours: int = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def _make_schedule_ctx(args: dict[str, Any], payload: dict[str, Any] | None = None) -> GuardContext:
    return GuardContext(
        payload=payload or {},
        ws_root=REPO_ROOT,
        topo={},
        tool_name="schedule",
        args=args,
        harness="antigravity",
        level="L1",
        velocity_tier="normal",
        forbid_edit_levels=set(),
        law_val="",
        l2_mode="strict",
        sniper_max_files=10,
    )


def test_normalize_contract_rel_preserves_dotfiles_and_strips_prefixes() -> None:
    assert _normalize_contract_rel(".ops/foo.py") == ".ops/foo.py"
    assert _normalize_contract_rel("./.ops/foo.py") == ".ops/foo.py"
    assert _normalize_contract_rel("././.dotdir/config.yml") == ".dotdir/config.yml"
    assert _normalize_contract_rel(r".\.ops\foo.py") == ".ops/foo.py"
    assert _normalize_contract_rel(r"\\?\D:\repo\.ops\foo.py") == "D:/repo/.ops/foo.py"


def test_parse_contract_sha256_preserves_dotfile_display(tmp_path: Path) -> None:
    manifest = tmp_path / "contract.sha256"
    manifest.write_text(
        f"{FAKE_HASH}  ./.ops/foo.py\n"
        f"{FAKE_HASH}  .dotdir/config.yml\n",
        encoding="utf-8",
    )
    pinned = _parse_contract_sha256(manifest, tmp_path)
    displays = {val[0] for val in pinned.values()}
    assert ".ops/foo.py" in displays
    assert ".dotdir/config.yml" in displays


def test_token_matches_target_normalizes_separators_and_wildcard(tmp_path: Path) -> None:
    target = tmp_path / ".ops" / "foo.py"
    target_key = str(target.resolve(strict=False)).lower()
    assert _token_matches_target({"path": "*"}, target_key, ".ops/foo.py", tmp_path) is True
    assert _token_matches_target({"path": r".\.ops\foo.py"}, target_key, ".ops/foo.py", tmp_path) is True
    assert _token_matches_target({"path": str(target)}, target_key, ".ops/foo.py", tmp_path) is True
    assert _token_matches_target({"path": "./.OPS/FOO.PY"}, target_key, ".ops/foo.py", tmp_path) is True
    assert _token_matches_target({"path": "other.py"}, target_key, ".ops/foo.py", tmp_path) is False


def test_contract_lock_denial_diagnostics_and_valid_unlock(tmp_path: Path) -> None:
    target = tmp_path / ".ops" / "foo.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")
    manifest = tmp_path / "contract.sha256"
    manifest.write_text(f"{FAKE_HASH}  .ops/foo.py\n", encoding="utf-8")

    # 1. Missing token
    msg = _check_contract_lock([str(target)], {}, tmp_path)
    assert msg is not None and "no matching unlock token for target" in msg

    # 2. Corrupt JSON
    unlock_file = tmp_path / ".ops" / "contract_unlock.json"
    unlock_file.write_text("{not valid json", encoding="utf-8")
    msg = _check_contract_lock([str(target)], {}, tmp_path)
    assert msg is not None and "corrupt unlock JSON" in msg
    unlock_file.unlink()

    # 3. Wrong authority
    msg = _check_contract_lock(
        [str(target)],
        {"contractUnlock": {"path": ".ops/foo.py", "unlocked_by": "L3", "Reason": "fix", "Expiry": _future_iso()}},
        tmp_path,
    )
    assert msg is not None and "unlock token must be authorized by L0/L1" in msg

    # 4. Missing Reason
    msg = _check_contract_lock(
        [str(target)],
        {"contractUnlock": {"path": ".ops/foo.py", "unlocked_by": "L1", "Reason": "  ", "Expiry": _future_iso()}},
        tmp_path,
    )
    assert msg is not None and "unlock token missing non-empty Reason" in msg

    # 5. Invalid / naive Expiry
    msg = _check_contract_lock(
        [str(target)],
        {"contractUnlock": {"path": ".ops/foo.py", "unlocked_by": "L1", "Reason": "fix", "Expiry": "2030-01-01T00:00:00"}},
        tmp_path,
    )
    assert msg is not None and "unlock token missing/invalid ISO-8601 UTC Expiry" in msg

    # 6. Expired Expiry
    msg = _check_contract_lock(
        [str(target)],
        {"contractUnlock": {"path": ".ops/foo.py", "unlocked_by": "L0", "Reason": "fix", "Expiry": _past_iso()}},
        tmp_path,
    )
    assert msg is not None and "unlock token expired" in msg

    # 7. Valid L0/L1 unlock allows
    unlock_file.write_text(
        json.dumps({"path": "./.ops/foo.py", "unlocked_by": "L1", "Reason": "approved fix", "Expiry": _future_iso()}),
        encoding="utf-8",
    )
    assert _check_contract_lock([str(target)], {}, tmp_path) is None


@pytest.mark.parametrize(
    "args",
    [
        {"DurationSeconds": 30, "Prompt": "daily hygiene"},
        {"TimerCondition": "any", "Prompt": "daily hygiene"},
        {"CronExpression": "0 9 * * *", "IsDaemon": False, "Prompt": "daily hygiene"},
        {"CronExpression": "* * * * *", "IsDaemon": True, "Prompt": "daily hygiene"},
        {"CronExpression": "*/1 * * * *", "IsDaemon": True, "Prompt": "daily hygiene"},
        {"CronExpression": "*/4 * * * *", "IsDaemon": True, "Prompt": "daily hygiene"},
        {"CronExpression": "0,3 * * * *", "IsDaemon": True, "Prompt": "daily hygiene"},
        {"CronExpression": "58,1 * * * *", "IsDaemon": True, "Prompt": "daily hygiene"},
        {"CronExpression": "*/0 * * * *", "IsDaemon": True, "Prompt": "daily hygiene"},
        {"CronExpression": "0 */0 * * *", "IsDaemon": True, "Prompt": "daily hygiene"},
        {"CronExpression": "0 9 * * 5-1", "IsDaemon": True, "Prompt": "daily hygiene"},
        {"CronExpression": "0 9 * * *", "IsDaemon": True, "Prompt": "check build progress"},
        {},
    ],
)
def test_schedule_guard_blocks_invalid_and_polling_calls(args: dict[str, Any]) -> None:
    assert _is_bus_child_wait_schedule("schedule", args, {}) is True
    res = check_bus_child_wait_schedule(_make_schedule_ctx(args))
    assert isinstance(res, dict) and res.get("decision") == "deny"


@pytest.mark.parametrize(
    ("cron_expr", "prompt"),
    [
        ("*/5 * * * *", "daily memory hygiene"),
        ("0 */6 * * *", "archive local telemetry"),
        ("0,15,30,45 * * * *", "compact local cache"),
        ("0 9 * * 1-5", "generate weekday summary"),
    ],
)
def test_schedule_guard_allows_legitimate_standing_daemons(cron_expr: str, prompt: str) -> None:
    args = {"CronExpression": cron_expr, "IsDaemon": True, "Prompt": prompt}
    assert _is_bus_child_wait_schedule("schedule", args, {}) is False
    assert check_bus_child_wait_schedule(_make_schedule_ctx(args)) is None


def test_schedule_guard_ignores_non_schedule_tools() -> None:
    assert _is_bus_child_wait_schedule("run_command", {"DurationSeconds": 10}, {}) is False
