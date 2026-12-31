"""Real behavioral tests for RSI consult and retire lifecycle integrity."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.rsi.consult import (
    _is_finite_number,
    _safe_load_json,
    consult_context,
)
from fractalpus.rsi.retire import (
    _read_json_dict,
    audit_retirements,
    execute_verified_rule_retirement,
)


def test_consult_rejects_non_finite_numeric_parameters(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)

    for bad in (float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValueError):
            consult_context(repo_root=repo, ops_dir=ops, budget_ms=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            consult_context(repo_root=repo, ops_dir=ops, cache_ttl_s=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            consult_context(repo_root=repo, ops_dir=ops, max_chars=bad)  # type: ignore[arg-type]


def test_is_finite_number_helper_rejects_bool_nan_inf() -> None:
    assert _is_finite_number(0) is True
    assert _is_finite_number(1.5) is True
    assert _is_finite_number(-42) is True
    assert _is_finite_number(True) is False
    assert _is_finite_number(False) is False
    assert _is_finite_number(math.nan) is False
    assert _is_finite_number(math.inf) is False
    assert _is_finite_number(-math.inf) is False
    assert _is_finite_number("1.0") is False


def test_consult_safe_load_json_rejects_non_finite_constants(tmp_path: Path) -> None:
    bad_file = tmp_path / "bad.json"
    bad_file.write_text('{"score": NaN, "ok": true}', encoding="utf-8")
    assert _safe_load_json(bad_file) is None

    inf_file = tmp_path / "inf.json"
    inf_file.write_text('{"score": Infinity}', encoding="utf-8")
    assert _safe_load_json(inf_file) is None

    good_file = tmp_path / "good.json"
    good_file.write_text('{"score": 1.25}', encoding="utf-8")
    assert _safe_load_json(good_file) == {"score": 1.25}


def test_retire_read_json_dict_rejects_non_finite_constants(tmp_path: Path) -> None:
    bad_file = tmp_path / "bad.json"
    bad_file.write_text('{"updated_utc": "2020-01-01", "val": NaN}', encoding="utf-8")
    assert _read_json_dict(bad_file) == {}

    good_file = tmp_path / "good.json"
    good_file.write_text('{"script_id": "demo", "val": 3.5}', encoding="utf-8")
    assert _read_json_dict(good_file) == {"script_id": "demo", "val": 3.5}


def test_audit_retirements_rejects_invalid_stale_days(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)

    for bad in (float("nan"), float("inf"), float("-inf"), -1, True, False):
        with pytest.raises(ValueError, match="invalid stale_days"):
            audit_retirements(repo_root=repo, ops_dir=ops, stale_days=bad, dry_run=True)  # type: ignore[arg-type]


def test_execute_verified_rule_retirement_fails_closed_on_invalid_inputs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    target = repo / "pcp" / "rules.md"
    target.parent.mkdir(parents=True)
    target.write_text("line 1\nOLD_RULE: remove me\nline 3\n", encoding="utf-8")

    # Non-finite canary_timeout_seconds must fail closed.
    res_nan = execute_verified_rule_retirement(
        repo_root=repo,
        ops_dir=ops,
        target_path=target,
        rule_marker="OLD_RULE",
        canary_timeout_seconds=float("nan"),
        negative_control_canary={"passed": True},
    )
    assert res_nan["retired"] is False
    assert res_nan["reason"] == "invalid_canary_timeout"
    assert "OLD_RULE" in target.read_text(encoding="utf-8")

    # Invalid line_number (0, negative, bool) must fail closed.
    for bad_line in (0, -2, True, False):
        res_line = execute_verified_rule_retirement(
            repo_root=repo,
            ops_dir=ops,
            target_path=target,
            line_number=bad_line,  # type: ignore[arg-type]
            negative_control_canary={"passed": True},
        )
        assert res_line["retired"] is False
        assert res_line["reason"] == "invalid_line_number"
    assert "OLD_RULE" in target.read_text(encoding="utf-8")

    # Valid canary and marker retires cleanly.
    res_ok = execute_verified_rule_retirement(
        repo_root=repo,
        ops_dir=ops,
        target_path=target,
        rule_marker="OLD_RULE",
        superseding_gate="scripts/check_organ_wiring.py",
        negative_control_canary={"passed": True},
    )
    assert res_ok["retired"] is True
    assert res_ok["removed_count"] == 1
    assert "OLD_RULE" not in target.read_text(encoding="utf-8")


def test_audit_retirements_skips_malformed_non_dict_jsonl_rows(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    gy = ops / "graveyard.jsonl"
    gy.write_text(
        '"not-a-dict"\n[1,2,3]\n'
        + json.dumps({"id": "scar-old", "expiry": "2020-01-01", "summary": "expired"})
        + "\n",
        encoding="utf-8",
    )

    result = audit_retirements(
        repo_root=repo,
        ops_dir=ops,
        now_utc="2026-01-01T00:00:00Z",
        dry_run=True,
    )
    assert result["expired_count"] == 1
    assert result["candidates"][0]["kind"] == "expired_graveyard"
