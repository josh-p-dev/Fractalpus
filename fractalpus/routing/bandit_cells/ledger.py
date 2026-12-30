"""Ledger parsing, outcome verification, and SQLite budget readers."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.routing.bandit_cells.models import BanditObservation


def _safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(out) or out < 0.0:
        return None
    return out


def _clamp_unit_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(out):
        return None
    return min(1.0, max(0.0, out))


def _parse_strict_outcome_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"pass", "passed", "ok", "success", "true"}:
            return True
        if norm in {"fail", "failed", "error", "false"}:
            return False
    return None


def _has_valid_pr_number(row: Mapping[str, Any]) -> bool:
    raw = row.get("pr_number")
    return isinstance(raw, int) and not isinstance(raw, bool) and raw > 0


def _has_nonempty_sha(row: Mapping[str, Any]) -> bool:
    for key in ("candidate_sha", "commit_sha"):
        raw = row.get(key)
        if isinstance(raw, str) and raw.strip():
            return True
    return False


def _has_verified_non_pr_receipt(row: Mapping[str, Any]) -> bool:
    if row.get("verified_non_pr_outcome") is not True:
        return False
    verdict = str(row.get("verifier_verdict") or "").strip().upper()
    return verdict in {"PASS", "FAIL"}


def _resolve_verified_pass_at_1(
    row: Mapping[str, Any],
    *,
    fallback_keys: Sequence[str] = (
        "verified_pass",
        "pass_at_1",
        "passed",
        "first_pass_merge",
        "merged",
        "first_pass_ci",
        "ci_passed",
        "outcome",
    ),
) -> bool | None:
    """Resolve canonical pass_at_1 without reversing verified reward direction."""
    if row.get("rolled_back") is True:
        return False
    raw_reward = row.get("reward_scalar")
    if raw_reward is not None and not isinstance(raw_reward, bool):
        try:
            reward_val = float(raw_reward)
        except (TypeError, ValueError, OverflowError):
            return None
        if math.isfinite(reward_val):
            return reward_val > 0.0
        return None
    if "verified_pass" in row and row["verified_pass"] is not None:
        parsed = _parse_strict_outcome_bool(row["verified_pass"])
        if parsed is not None:
            return parsed
    verdict = str(row.get("verifier_verdict") or "").strip().upper()
    if verdict == "PASS" and row.get("verified_non_pr_outcome") is True:
        return True
    if verdict == "FAIL":
        return False
    for key in fallback_keys:
        if key in row and row[key] is not None:
            parsed = _parse_strict_outcome_bool(row[key])
            if parsed is not None:
                return parsed
    if verdict == "PASS":
        return True
    return None


def _is_verified_outcome_row(row: Mapping[str, Any]) -> bool:
    """Strict Rev-57 verified-outcome contract: reject unverified / legacy synthetic / retirement-only rows."""
    if row.get("outcome_verified") is not True:
        return False
    if row.get("retirement_only") is True:
        return False
    return (
        _has_valid_pr_number(row)
        or _has_nonempty_sha(row)
        or _has_verified_non_pr_receipt(row)
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _event_key(row: Mapping[str, Any]) -> str:
    """Stable across re-reads and JSON field reordering, including legacy rows."""
    return hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()


def measured_cost(row: Mapping[str, Any], previous: BanditObservation | None = None) -> float | None:
    """An omitted measurement leaves prior spend intact. An explicit zero replaces it."""
    for cost_field in ("actual_usd", "cost_usd", "token_cost_usd"):
        value = _safe_float(row.get(cost_field))
        if value is not None:
            return value
    return previous.cost_usd if previous is not None else None


def tier_outcome_rows(
    root: Path, unwritten: Sequence[dict[str, Any]] = (),
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Overlay failed appends only until a new verified tier row supersedes them."""
    rows = _read_jsonl(root / "tier_outcomes.jsonl")
    try:
        state = json.loads((root / "routing" / "thompson_state.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    saved = state.get("pending_tier_outcomes", {}) if isinstance(state, dict) else {}
    if not isinstance(saved, dict):
        saved = {}
    if not saved and not unwritten:
        return rows, {}
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        cid = str(row.get("conversation_id") or "").strip()
        if cid and _is_verified_outcome_row(row):
            latest[cid] = row

    pending: dict[str, dict[str, Any]] = {}
    for row in [*saved.values(), *unwritten]:
        if not isinstance(row, dict):
            continue
        cid = str(row.get("conversation_id") or "").strip()
        if not cid or not _is_verified_outcome_row(row):
            continue
        anchor = _event_key(latest[cid]) if cid in latest else None
        if row.get("supersedes_tier_key", anchor) == anchor:
            pending[cid] = {**row, "supersedes_tier_key": anchor}
    rows.extend(pending.values())
    return rows, pending


def _load_budget_actuals(db_path: Path) -> dict[str, float]:
    """Read ``reservation_id -> actual_usd`` from SQLite in read-only mode."""
    if not db_path.is_file():
        return {}
    actuals: dict[str, float] = {}
    conn: sqlite3.Connection | None = None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    except (sqlite3.Error, ValueError, OSError):
        try:
            conn = sqlite3.connect(str(db_path), timeout=2.0)
        except sqlite3.Error:
            return {}
    try:
        cur = conn.execute(
            "SELECT reservation_id, actual_usd FROM reservations WHERE actual_usd IS NOT NULL"
        )
        for res_id, raw_actual in cur.fetchall():
            if not res_id:
                continue
            val = _safe_float(raw_actual)
            if val is not None:
                actuals[str(res_id)] = val
    except sqlite3.Error:
        return {}
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    return actuals
