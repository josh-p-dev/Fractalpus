"""Behavioral & adversarial tests for cross-workspace token/cost attribution rollup."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger_rollup_cell import (
    MultiWorkspaceCostReport as CellMultiWorkspaceCostReport,
)
from fractalpus.budget.ledger_rollup_cell import (
    WorkspaceCostRecord as CellWorkspaceCostRecord,
)
from fractalpus.budget.ledger_rollup_cell import (
    rollup_multi_workspace_costs as cell_rollup_multi_workspace_costs,
)
from fractalpus.budget.ledger_rollup_cell import (
    rollup_workspace_costs as cell_rollup_workspace_costs,
)
from fractalpus.budget.multi_workspace_cost_rollup import (
    MultiWorkspaceCostReport,
    WorkspaceCostRecord,
    rollup_multi_workspace_costs,
)


def _write_jsonl(path: Path, lines: list[dict[str, Any] | str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = [
        line if isinstance(line, str) else json.dumps(line) for line in lines
    ]
    path.write_text("\n".join(rendered) + ("\n" if rendered else ""), encoding="utf-8")
    return path


def _assert_exact_usd_str(raw: Any, expected: Decimal) -> None:
    assert isinstance(raw, str)
    assert "e" not in raw.lower(), f"unexpected scientific notation: {raw!r}"
    assert Decimal(raw) == expected


def test_three_workspaces_overlapping_event_ids_first_seen_wins(tmp_path: Path) -> None:
    alpha_path = _write_jsonl(
        tmp_path / "ws-alpha.jsonl",
        [
            {
                "event_id": "evt-shared-1",
                "epic": "epic-core",
                "role": "builder",
                "input_tokens": 100,
                "output_tokens": 50,
                "cached_tokens": 20,
                "cost_usd": "0.10",
                "ts_utc": "2026-01-01T00:00:01+00:00",
            },
            # In-file replay of evt-shared-1 with different values (must be ignored)
            {
                "event_id": "evt-shared-1",
                "epic": "epic-poison",
                "role": "poison",
                "input_tokens": 9999,
                "output_tokens": 9999,
                "cached_tokens": 9999,
                "cost_usd": "99.99",
                "ts_utc": "2026-01-01T00:00:02+00:00",
            },
            {
                "event_id": "evt-alpha-only",
                "epic": "epic-core",
                "role": "reviewer",
                "input_tokens": 200,
                "output_tokens": 40,
                "cached_tokens": 10,
                "cost_usd": "0.05",
                "ts_utc": "2026-01-01T00:00:03+00:00",
            },
        ],
    )
    beta_path = _write_jsonl(
        tmp_path / "ws-beta.jsonl",
        [
            # Cross-workspace replay of evt-shared-1 (must be ignored; first-seen wins)
            {
                "event_id": "evt-shared-1",
                "epic": "epic-beta-override",
                "role": "tester",
                "input_tokens": 500,
                "output_tokens": 500,
                "cached_tokens": 500,
                "cost_usd": "5.00",
                "ts_utc": "2026-01-01T00:01:00+00:00",
            },
            {
                "event_id": "evt-shared-2",
                "epic": "epic-observability",
                "role": "builder",
                "input_tokens": 300,
                "output_tokens": 100,
                "cached_tokens": 50,
                "cost_usd": "0.20",
                "ts_utc": "2026-01-01T00:01:01+00:00",
            },
        ],
    )
    gamma_path = _write_jsonl(
        tmp_path / "ws-gamma.jsonl",
        [
            # Replay of evt-shared-2 from ws-beta (must be ignored)
            {
                "event_id": "evt-shared-2",
                "epic": "epic-gamma-override",
                "role": "tester",
                "input_tokens": 777,
                "output_tokens": 777,
                "cached_tokens": 777,
                "cost_usd": "7.77",
                "ts_utc": "2026-01-01T00:02:00+00:00",
            },
            {
                "event_id": "evt-gamma-only",
                "epic": "epic-observability",
                "role": "verifier",
                "input_tokens": 50,
                "output_tokens": 25,
                "cached_tokens": 5,
                "cost_usd": "0.002500",
                "ts_utc": "2026-01-01T00:02:01+00:00",
            },
        ],
    )

    report = rollup_multi_workspace_costs(
        {
            "ws-alpha": alpha_path,
            "ws-beta": beta_path,
            "ws-gamma": gamma_path,
        }
    )

    assert isinstance(report, MultiWorkspaceCostReport)
    assert report.total_events == 4
    assert report.total_input_tokens == 100 + 200 + 300 + 50
    assert report.total_output_tokens == 50 + 40 + 100 + 25
    assert report.total_cached_tokens == 20 + 10 + 50 + 5
    assert report.total_cost_usd == Decimal("0.3525")
    assert report.duplicate_events_skipped == 3
    assert report.corrupt_lines_skipped == 0
    assert report.warnings == ()

    # per_workspace
    assert list(report.per_workspace) == ["ws-alpha", "ws-beta", "ws-gamma"]
    assert report.per_workspace["ws-alpha"]["events"] == 2
    assert report.per_workspace["ws-alpha"]["input_tokens"] == 300
    assert report.per_workspace["ws-alpha"]["output_tokens"] == 90
    assert report.per_workspace["ws-alpha"]["cached_tokens"] == 30
    _assert_exact_usd_str(report.per_workspace["ws-alpha"]["cost_usd"], Decimal("0.15"))

    assert report.per_workspace["ws-beta"]["events"] == 1
    assert report.per_workspace["ws-beta"]["input_tokens"] == 300
    assert report.per_workspace["ws-beta"]["output_tokens"] == 100
    assert report.per_workspace["ws-beta"]["cached_tokens"] == 50
    _assert_exact_usd_str(report.per_workspace["ws-beta"]["cost_usd"], Decimal("0.20"))

    assert report.per_workspace["ws-gamma"]["events"] == 1
    assert report.per_workspace["ws-gamma"]["input_tokens"] == 50
    assert report.per_workspace["ws-gamma"]["output_tokens"] == 25
    assert report.per_workspace["ws-gamma"]["cached_tokens"] == 5
    _assert_exact_usd_str(
        report.per_workspace["ws-gamma"]["cost_usd"], Decimal("0.0025")
    )

    # per_epic
    assert list(report.per_epic) == ["epic-core", "epic-observability"]
    assert report.per_epic["epic-core"]["events"] == 2
    _assert_exact_usd_str(report.per_epic["epic-core"]["cost_usd"], Decimal("0.15"))
    assert report.per_epic["epic-observability"]["events"] == 2
    _assert_exact_usd_str(
        report.per_epic["epic-observability"]["cost_usd"], Decimal("0.2025")
    )

    # per_role
    assert list(report.per_role) == ["builder", "reviewer", "verifier"]
    assert report.per_role["builder"]["events"] == 2
    _assert_exact_usd_str(report.per_role["builder"]["cost_usd"], Decimal("0.30"))
    assert report.per_role["reviewer"]["events"] == 1
    _assert_exact_usd_str(report.per_role["reviewer"]["cost_usd"], Decimal("0.05"))
    assert report.per_role["verifier"]["events"] == 1
    _assert_exact_usd_str(report.per_role["verifier"]["cost_usd"], Decimal("0.0025"))


def test_micro_dollar_decimal_precision_no_float_drift() -> None:
    micro_records = [
        {
            "workspace_id": "ws-micro",
            "event_id": f"m-{idx}",
            "epic": "epic-precision",
            "role": "worker",
            "input_tokens": 1,
            "output_tokens": 1,
            "cached_tokens": 0,
            "cost_usd": "0.000001",
            "ts_utc": "2026-01-01T00:00:00+00:00",
        }
        for idx in range(3000)
    ]
    report_micro = rollup_multi_workspace_costs({"ws-micro": micro_records})
    assert report_micro.total_events == 3000
    assert report_micro.total_cost_usd == Decimal("0.003")
    _assert_exact_usd_str(report_micro.to_dict()["total_cost_usd"], Decimal("0.003"))

    classic_records = [
        {
            "event_id": "c-1",
            "epic": "epic-fp",
            "role": "worker",
            "input_tokens": 10,
            "output_tokens": 5,
            "cached_tokens": 0,
            "cost_usd": 0.1,
            "ts_utc": "2026-01-01T00:00:00+00:00",
        },
        {
            "event_id": "c-2",
            "epic": "epic-fp",
            "role": "worker",
            "input_tokens": 10,
            "output_tokens": 5,
            "cached_tokens": 0,
            "cost_usd": 0.2,
            "ts_utc": "2026-01-01T00:00:01+00:00",
        },
    ]
    report_classic = rollup_multi_workspace_costs({"ws-fp": classic_records})
    assert report_classic.total_cost_usd == Decimal("0.3")
    serialized_total = report_classic.to_dict()["total_cost_usd"]
    _assert_exact_usd_str(serialized_total, Decimal("0.3"))
    assert "000000000000" not in serialized_total


@pytest.mark.parametrize(
    "bad_cost",
    [
        -0.01,
        "-0.000001",
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
        "NaN",
        "Infinity",
        "-Infinity",
        "not-a-number",
    ],
)
def test_invalid_cost_values_rejected(bad_cost: Any) -> None:
    with pytest.raises(ValueError):
        WorkspaceCostRecord.from_mapping(
            {
                "event_id": "evt-bad-cost",
                "epic": "epic-sec",
                "role": "tester",
                "input_tokens": 1,
                "output_tokens": 1,
                "cached_tokens": 0,
                "cost_usd": bad_cost,
                "ts_utc": "2026-01-01T00:00:00+00:00",
            },
            default_workspace_id="ws-sec",
        )


@pytest.mark.parametrize(
    "override",
    [
        {"event_id": ""},
        {"event_id": "   "},
        {"input_tokens": -1},
        {"input_tokens": True},
        {"output_tokens": False},
        {"cached_tokens": -5},
    ],
)
def test_invalid_record_fields_rejected(override: dict[str, Any]) -> None:
    base: dict[str, Any] = {
        "event_id": "evt-ok",
        "epic": "epic-sec",
        "role": "tester",
        "input_tokens": 1,
        "output_tokens": 1,
        "cached_tokens": 0,
        "cost_usd": "0.01",
        "ts_utc": "2026-01-01T00:00:00+00:00",
    }
    base.update(override)
    with pytest.raises(ValueError):
        WorkspaceCostRecord.from_mapping(base, default_workspace_id="ws-sec")


def test_realized_spend_usd_fallback() -> None:
    rec = WorkspaceCostRecord.from_mapping(
        {
            "event_id": "evt-fallback",
            "epic": "epic-fb",
            "role": "worker",
            "input_tokens": 10,
            "output_tokens": 20,
            "cached_tokens": 0,
            "realized_spend_usd": "0.004200",
            "ts_utc": "2026-01-01T00:00:00+00:00",
        },
        default_workspace_id="ws-fb",
    )
    assert rec.cost_usd == Decimal("0.0042")
    _assert_exact_usd_str(rec.to_dict()["cost_usd"], Decimal("0.0042"))


def test_resilience_missing_empty_and_corrupt_lines(tmp_path: Path) -> None:
    missing_path = tmp_path / "does-not-exist.jsonl"
    empty_path = _write_jsonl(tmp_path / "empty.jsonl", ["", "   "])
    mixed_path = _write_jsonl(
        tmp_path / "mixed.jsonl",
        [
            "{not valid json",
            "[1, 2, 3]",
            {
                "event_id": "evt-neg",
                "epic": "epic-err",
                "role": "worker",
                "input_tokens": 1,
                "output_tokens": 1,
                "cached_tokens": 0,
                "cost_usd": "-0.5",
            },
            {
                "event_id": "evt-valid",
                "epic": "epic-ok",
                "role": "builder",
                "input_tokens": 12,
                "output_tokens": 8,
                "cached_tokens": 4,
                "cost_usd": "0.125",
                "ts_utc": "2026-01-01T00:00:00+00:00",
            },
        ],
    )

    report = rollup_multi_workspace_costs(
        {
            "ws-missing": missing_path,
            "ws-empty": empty_path,
            "ws-mixed": mixed_path,
        },
        fail_closed=False,
    )

    assert report.total_events == 1
    assert report.total_input_tokens == 12
    assert report.total_output_tokens == 8
    assert report.total_cached_tokens == 4
    assert report.total_cost_usd == Decimal("0.125")
    assert report.corrupt_lines_skipped == 3
    assert len(report.warnings) >= 4
    assert any("ws-missing" in w for w in report.warnings)
    assert any("ws-mixed" in w for w in report.warnings)


def test_fail_closed_raises_on_missing_and_corrupt(tmp_path: Path) -> None:
    missing_path = tmp_path / "missing.jsonl"
    with pytest.raises(FileNotFoundError):
        rollup_multi_workspace_costs({"ws-miss": missing_path}, fail_closed=True)

    bad_json_path = _write_jsonl(tmp_path / "bad_json.jsonl", ["{corrupt"])
    with pytest.raises(ValueError):
        rollup_multi_workspace_costs({"ws-bad": bad_json_path}, fail_closed=True)

    non_mapping_path = _write_jsonl(tmp_path / "non_map.jsonl", ['["not", "dict"]'])
    with pytest.raises(ValueError):
        rollup_multi_workspace_costs({"ws-list": non_mapping_path}, fail_closed=True)

    invalid_schema_path = _write_jsonl(
        tmp_path / "invalid_schema.jsonl",
        [
            {
                "event_id": "evt-nan",
                "epic": "epic-x",
                "role": "worker",
                "input_tokens": 1,
                "output_tokens": 1,
                "cached_tokens": 0,
                "cost_usd": "NaN",
            }
        ],
    )
    with pytest.raises(ValueError):
        rollup_multi_workspace_costs(
            {"ws-invalid": invalid_schema_path}, fail_closed=True
        )


def test_atomic_receipt_write_roundtrip_and_utc_timestamp(tmp_path: Path) -> None:
    ledger_path = _write_jsonl(
        tmp_path / "ws-receipt.jsonl",
        [
            {
                "event_id": "evt-r1",
                "epic": "epic-receipt",
                "role": "builder",
                "input_tokens": 42,
                "output_tokens": 21,
                "cached_tokens": 7,
                "cost_usd": "0.000123",
                "ts_utc": "2026-01-01T00:00:00+00:00",
            },
            {
                "event_id": "evt-r2",
                "epic": "epic-receipt",
                "role": "verifier",
                "input_tokens": 8,
                "output_tokens": 9,
                "cached_tokens": 0,
                "cost_usd": "0.000007",
                "ts_utc": "2026-01-01T00:00:01+00:00",
            },
        ],
    )
    receipt_path = tmp_path / "out" / "receipt.json"

    report = rollup_multi_workspace_costs(
        {"ws-receipt": ledger_path},
        receipt_path=receipt_path,
    )

    assert receipt_path.is_file()
    loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
    expected_dict = report.to_dict()
    assert loaded == expected_dict
    _assert_exact_usd_str(loaded["total_cost_usd"], Decimal("0.00013"))
    _assert_exact_usd_str(
        loaded["per_workspace"]["ws-receipt"]["cost_usd"], Decimal("0.00013")
    )

    parsed_ts = datetime.fromisoformat(loaded["generated_at_utc"])
    assert parsed_ts.tzinfo is not None
    assert parsed_ts.utcoffset() == timedelta(0)
    assert parsed_ts.astimezone(timezone.utc) == parsed_ts


def test_wired_ledger_rollup_cell_entrypoint_parity(tmp_path: Path) -> None:
    assert CellMultiWorkspaceCostReport is MultiWorkspaceCostReport
    assert CellWorkspaceCostRecord is WorkspaceCostRecord

    alpha = _write_jsonl(
        tmp_path / "alpha.jsonl",
        [
            {
                "event_id": "p-1",
                "epic": "epic-parity",
                "role": "builder",
                "input_tokens": 100,
                "output_tokens": 50,
                "cached_tokens": 10,
                "cost_usd": "0.1",
                "ts_utc": "2026-01-01T00:00:00+00:00",
            }
        ],
    )
    beta = [
        WorkspaceCostRecord(
            workspace_id="ws-beta",
            event_id="p-2",
            epic="epic-parity",
            role="verifier",
            input_tokens=200,
            output_tokens=75,
            cached_tokens=25,
            cost_usd=Decimal("0.2"),
            ts_utc="2026-01-01T00:00:01+00:00",
        ),
        # Duplicate across workspace
        WorkspaceCostRecord(
            workspace_id="ws-beta",
            event_id="p-1",
            epic="epic-dup",
            role="dup",
            input_tokens=999,
            output_tokens=999,
            cached_tokens=999,
            cost_usd=Decimal("9.99"),
            ts_utc="2026-01-01T00:00:02+00:00",
        ),
    ]
    sources = {"ws-alpha": alpha, "ws-beta": beta}

    direct = rollup_multi_workspace_costs(sources).to_dict()
    via_cell_multi = cell_rollup_multi_workspace_costs(sources).to_dict()
    via_cell_helper = cell_rollup_workspace_costs(sources).to_dict()

    for result in (via_cell_multi, via_cell_helper):
        direct_cmp = {k: v for k, v in direct.items() if k != "generated_at_utc"}
        result_cmp = {k: v for k, v in result.items() if k != "generated_at_utc"}
        assert result_cmp == direct_cmp
        _assert_exact_usd_str(result["total_cost_usd"], Decimal("0.3"))
