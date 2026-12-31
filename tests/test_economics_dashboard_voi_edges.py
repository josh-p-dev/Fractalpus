"""Edge and fail-closed validation tests for Economics Dashboard & VOI Manifest Compiler."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.economics.live_compounding_dashboard import (
    ReceiptRecord,
    _parse_timestamp,
    _read_json_or_jsonl,
    _record_from_mapping,
    _safe_float,
    _safe_int,
    build_dashboard_snapshot,
    render_dashboard_markdown,
    snapshot_to_dict,
)
from fractalpus.voi_planner.manifest_compiler import (
    _build_conversation_entries,
    _normalize_epic_issue,
    compile_voi_scout_manifest,
    run_stage1_voi_scouting,
)


def _make_receipt(**overrides) -> ReceiptRecord:
    defaults = {
        "repo_label": "demo-repo",
        "source": "hosted_jev",
        "tier": "s1",
        "timestamp": 1_700_000_000.0,
        "cost_usd": 0.25,
        "baseline_cost_usd": 1.0,
        "tokens_in": 100,
        "tokens_out": 50,
        "latency_ms": 120.0,
        "prs_merged": 1,
        "tasks_completed": 2,
        "model": "jev-1.16.0",
        "shift_id": "shift-1",
        "provenance": "unit_verified",
    }
    defaults.update(overrides)
    return ReceiptRecord(**defaults)


# ---------------------------------------------------------------------------
# Economics Live Compounding Dashboard
# ---------------------------------------------------------------------------


def test_dashboard_valid_snapshot_dict_and_markdown(tmp_path: Path) -> None:
    r1 = _make_receipt(shift_id="shift-1", cost_usd=0.5, baseline_cost_usd=1.0, prs_merged=1)
    r2 = _make_receipt(
        shift_id="shift-2",
        tier="smartscript",
        cost_usd=0.0,
        baseline_cost_usd=1.0,
        prs_merged=2,
        smartscript_reused=True,
        smartscript_zero_dollar_hit=True,
    )
    snap = build_dashboard_snapshot([tmp_path], shift_hours=4.0, explicit_receipts=[r1, r2])
    assert snap.total_receipts == 2
    assert snap.total_prs_merged == 3
    assert snap.total_arbitrage_savings_usd == pytest.approx(1.5)
    assert snap.latest_delta is not None

    as_dict = snapshot_to_dict(snap)
    assert as_dict["total_receipts"] == 2
    assert as_dict["repo_count"] == 2

    md = render_dashboard_markdown(snap)
    assert "Live Autonomous Multi-Repo Economic Compounding Dashboard" in md
    assert "shift-1" in md
    assert "shift-2" in md


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), "nan", "inf", "-inf"])
def test_dashboard_safe_float_and_parse_timestamp_reject_non_finite(bad) -> None:
    with pytest.raises(ValueError):
        _safe_float(bad)
    with pytest.raises(ValueError):
        _parse_timestamp(bad)


@pytest.mark.parametrize("bad", [True, False, float("nan"), float("inf"), "abc", "1.5", "inf"])
def test_dashboard_safe_int_rejects_invalid(bad) -> None:
    with pytest.raises(ValueError):
        _safe_int(bad)


def test_dashboard_safe_int_none_returns_default() -> None:
    assert _safe_int(None, 7) == 7


@pytest.mark.parametrize("bad_hours", [True, False, 0, -1.0, float("nan"), float("inf"), float("-inf")])
def test_dashboard_build_snapshot_rejects_invalid_shift_hours(tmp_path: Path, bad_hours) -> None:
    with pytest.raises(ValueError):
        build_dashboard_snapshot([tmp_path], shift_hours=bad_hours)


@pytest.mark.parametrize(
    "field,value",
    [
        ("timestamp", float("nan")),
        ("timestamp", float("inf")),
        ("timestamp", -1.0),
        ("cost_usd", float("nan")),
        ("cost_usd", -0.01),
        ("baseline_cost_usd", float("-inf")),
        ("baseline_cost_usd", -1.0),
        ("latency_ms", float("inf")),
        ("latency_ms", -5.0),
        ("tokens_in", -1),
        ("tokens_in", True),
        ("tokens_out", -1),
        ("prs_merged", -1),
        ("tasks_completed", -1),
    ],
)
def test_dashboard_build_snapshot_rejects_bad_explicit_receipt(
    tmp_path: Path, field: str, value
) -> None:
    rec = _make_receipt(**{field: value})
    with pytest.raises(ValueError):
        build_dashboard_snapshot([tmp_path], explicit_receipts=[rec])


def test_dashboard_read_json_or_jsonl_fails_closed(tmp_path: Path) -> None:
    bad_jsonl = tmp_path / "bad.jsonl"
    bad_jsonl.write_text('{"ok": 1}\n{not valid json}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Malformed JSONL"):
        _read_json_or_jsonl(bad_jsonl)

    non_mapping_jsonl = tmp_path / "list.jsonl"
    non_mapping_jsonl.write_text("[1, 2, 3]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Expected JSON object"):
        _read_json_or_jsonl(non_mapping_jsonl)

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken json", encoding="utf-8")
    with pytest.raises(ValueError, match="Malformed JSON/JSONL"):
        _read_json_or_jsonl(bad_json)

    scalar_json = tmp_path / "scalar.json"
    scalar_json.write_text(json.dumps(42), encoding="utf-8")
    with pytest.raises(ValueError, match="Expected JSON object or array"):
        _read_json_or_jsonl(scalar_json)


def test_dashboard_record_from_mapping_rejects_non_mapping_and_bad_numbers() -> None:
    with pytest.raises(ValueError, match="Expected mapping row"):
        _record_from_mapping(["not", "a", "mapping"], repo_label="r", source="s", default_tier="s1")  # type: ignore[arg-type]

    for row in (
        {"cost_usd": float("nan")},
        {"cost_usd": -0.5},
        {"baseline_cost_usd": float("inf")},
        {"latency_ms": -10.0},
        {"tokens_in": -1},
        {"prs_merged": -2},
        {"timestamp": float("-inf")},
    ):
        with pytest.raises(ValueError):
            _record_from_mapping(row, repo_label="r", source="s", default_tier="s1")


def test_dashboard_empty_repo_handled_cleanly(tmp_path: Path) -> None:
    snap = build_dashboard_snapshot([tmp_path])
    assert snap.total_receipts == 0
    assert snap.shifts == []
    assert snap.latest_delta is None


# ---------------------------------------------------------------------------
# VOI Planner Manifest Compiler
# ---------------------------------------------------------------------------


def test_voi_normalize_epic_issue_valid_and_invalid() -> None:
    assert _normalize_epic_issue(None) is None
    assert _normalize_epic_issue(42) == 42
    assert _normalize_epic_issue("#123") == 123
    assert _normalize_epic_issue("EPIC-9") == "EPIC-9"
    assert _normalize_epic_issue("   ") is None

    for bad in (True, False, 3.14, ["123"], {"id": 1}):
        with pytest.raises(ValueError):
            _normalize_epic_issue(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"target_id": ""},
        {"target_id": "   "},
        {"voi_per_token": float("nan")},
        {"voi_per_token": float("inf")},
        {"net_voi": float("-inf")},
        {"estimated_tokens": -1},
        {"estimated_tokens": True},
        {"estimated_tokens": 1.5},
    ],
)
def test_voi_build_conversation_entries_rejects_bad_valuation(kwargs: dict) -> None:
    base = {
        "target_id": "src/app.py",
        "voi_per_token": 0.01,
        "net_voi": 1.2,
        "estimated_tokens": 500,
    }
    base.update(kwargs)
    with pytest.raises(ValueError):
        _build_conversation_entries([SimpleNamespace(**base)])


def test_voi_compile_and_stage1_empty_repo(tmp_path: Path) -> None:
    manifest = compile_voi_scout_manifest(tmp_path)
    assert manifest["parallelism_mode"] == "unlimited"
    assert manifest["conversations"] == []
    assert manifest["allocator_summary"]["selected_count"] == 0

    stage1 = run_stage1_voi_scouting(tmp_path)
    assert stage1["schema_version"] == "1.0"
    assert stage1["parallelism_mode"] == "unlimited"
    assert stage1["total_candidate_count"] == 0
    assert stage1["stopping_receipt"]["stop_reason"] == "no_candidates"
    assert math.isfinite(stage1["token_reduction_pct"])


def test_voi_compile_and_stage1_reject_invalid_inputs(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        compile_voi_scout_manifest("")
    with pytest.raises(ValueError):
        compile_voi_scout_manifest(tmp_path, budget_tokens=-1)
    with pytest.raises(ValueError):
        compile_voi_scout_manifest(tmp_path, budget_tokens=True)

    with pytest.raises(ValueError):
        run_stage1_voi_scouting("")
    with pytest.raises(ValueError):
        run_stage1_voi_scouting(tmp_path, budget_tokens=-10)
    for bad_cost in (float("nan"), float("inf"), float("-inf"), -0.01, True):
        with pytest.raises(ValueError):
            run_stage1_voi_scouting(tmp_path, cost_per_1k_tokens=bad_cost)  # type: ignore[arg-type]


def test_voi_compile_and_stage1_with_real_candidate_file(tmp_path: Path) -> None:
    sample = tmp_path / "module_a.py"
    sample.write_text("def compute(x: int) -> int:\n    return x * 2\n", encoding="utf-8")

    manifest = compile_voi_scout_manifest(tmp_path, epic_issue=99, ticket_issue=100)
    assert manifest["parallelism_mode"] == "unlimited"
    assert "allocator_summary" in manifest

    stage1 = run_stage1_voi_scouting(
        tmp_path,
        epic_description="compute",
        epic_issue="#99",
        cost_per_1k_tokens=0.05,
    )
    assert stage1["total_candidate_count"] >= 1
    assert stage1["scout_manifest"]["parallelism_mode"] == "unlimited"
