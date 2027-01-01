"""Behavioral tests for capability savings attribution and MCP ledger reporting."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.economics.capability_savings_ledger import (
    DEFAULT_COST_USD_PER_1K_TOKENS,
    DEFAULT_LATENCY_SAVED_MS_PER_EFFECTIVE,
    DEFAULT_TOKENS_SAVED_PER_EFFECTIVE,
    LEDGER_FILENAME,
    compute_capability_savings_attribution,
    discover_exec_receipt_sources,
    discover_ledger_shards,
    summarize_capability_savings,
)
from fractalpus.mcp_server.octopus_ledger_tools import call_octopus_ledger_tool


def _write_jsonl(path: Path, records: list[dict[str, object] | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        rec if isinstance(rec, str) else json.dumps(rec, sort_keys=True)
        for rec in records
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")


def test_rollup_across_active_rotated_shards_and_exec_receipts(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"

    # Active ledger shard with explicit top-level savings
    _write_jsonl(
        ops_dir / LEDGER_FILENAME,
        [
            {
                "organ_id": "organ_alpha",
                "event_type": "effective",
                "effective": True,
                "tokens_saved_est": 1000,
                "latency_saved_ms": 200.0,
                "cost_usd_saved": 0.005,
            }
        ],
    )
    # Rotated shard .1 with nested metrics savings
    _write_jsonl(
        ops_dir / f"{LEDGER_FILENAME}.1",
        [
            {
                "organ_id": "organ_beta",
                "status": "effective",
                "metrics": {
                    "tokens_saved": 500,
                    "latency_saved_ms": 150.0,
                    "cost_usd_saved": 0.002,
                },
            }
        ],
    )
    # Rotated dated shard with nested savings object
    _write_jsonl(
        ops_dir / "capability_ledger.2026-12.jsonl",
        [
            {
                "organ_id": "organ_alpha",
                "effective": True,
                "savings": {
                    "tokens_saved_est": 400,
                    "latency_saved_ms": 80.0,
                },
            }
        ],
    )
    # exec_receipts/*.json with ok=True and explicit detail savings
    _write_json(
        ops_dir / "exec_receipts" / "r1.json",
        {
            "organ_id": "organ_gamma",
            "ok": True,
            "detail": {
                "tokens_saved_est": 300,
                "latency_saved_ms": 60.0,
                "cost_usd_saved": 0.001,
            },
        },
    )
    # exec_receipts.jsonl with ok=True and explicit savings
    _write_jsonl(
        ops_dir / "exec_receipts.jsonl",
        [
            {
                "organ_id": "organ_beta",
                "ok": True,
                "tokens_saved_est": 200,
                "latency_saved_ms": 40.0,
                "cost_usd_saved": 0.0006,
            }
        ],
    )

    result = compute_capability_savings_attribution(ops_dir)
    totals = result["totals"]

    assert result["schema_version"] == "1.0"
    assert totals["tokens_saved_est"] == 2400
    assert totals["latency_saved_ms"] == 530.0
    assert totals["cost_usd_saved"] > 0.0
    assert totals["effective_count"] == 5
    assert totals["shards_scanned"] == 3
    assert totals["exec_receipt_sources_scanned"] == 2
    assert totals["explicit_savings_events"] == 5
    assert totals["fallback_attributed_events"] == 0
    assert {"organ_alpha", "organ_beta", "organ_gamma"} <= set(result["by_organ"])
    assert summarize_capability_savings(ops_dir) == totals


def test_fallback_attribution_for_effective_events_without_explicit_savings(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / LEDGER_FILENAME,
        [
            {
                "organ_id": "organ_explicit",
                "effective": True,
                "tokens_saved_est": 600,
                "latency_saved_ms": 90.0,
                "cost_usd_saved": 0.0018,
            },
            {
                "organ_id": "organ_fallback",
                "event_type": "effective",
            },
            {
                "organ_id": "organ_fallback_status",
                "status": "effective",
            },
        ],
    )

    result = compute_capability_savings_attribution(ops_dir)
    totals = result["totals"]

    expected_tokens = 600 + 2 * DEFAULT_TOKENS_SAVED_PER_EFFECTIVE
    expected_latency = 90.0 + 2 * DEFAULT_LATENCY_SAVED_MS_PER_EFFECTIVE
    expected_fallback_cost = round(
        (DEFAULT_TOKENS_SAVED_PER_EFFECTIVE / 1000.0) * DEFAULT_COST_USD_PER_1K_TOKENS,
        6,
    )

    assert totals["explicit_savings_events"] == 1
    assert totals["fallback_attributed_events"] == 2
    assert totals["tokens_saved_est"] == expected_tokens
    assert totals["latency_saved_ms"] == expected_latency
    assert totals["cost_usd_saved"] >= round(0.0018 + 2 * expected_fallback_cost, 6) - 1e-6


def test_zero_division_guards_and_malformed_resilience(tmp_path: Path) -> None:
    missing_ops = tmp_path / "does_not_exist"
    missing_result = compute_capability_savings_attribution(missing_ops)
    assert missing_result["totals"]["effectiveness_rate"] == 0.0
    assert missing_result["totals"]["tokens_saved_est"] == 0
    assert missing_result["totals"]["malformed_lines_skipped"] == 0

    empty_ops = tmp_path / "empty_ops"
    empty_ops.mkdir(parents=True)
    (empty_ops / LEDGER_FILENAME).write_text("", encoding="utf-8")
    empty_result = compute_capability_savings_attribution(empty_ops)
    assert empty_result["totals"]["effectiveness_rate"] == 0.0
    assert empty_result["totals"]["tokens_saved_est"] == 0

    corrupt_ops = tmp_path / "corrupt_ops"
    _write_jsonl(
        corrupt_ops / LEDGER_FILENAME,
        [
            "{not-valid-json",
            "[]",
            "42",
            {"organ_id": "organ_zero", "effective": False, "invoked": False},
        ],
    )
    corrupt_result = compute_capability_savings_attribution(corrupt_ops)
    assert corrupt_result["totals"]["effectiveness_rate"] == 0.0
    assert corrupt_result["totals"]["malformed_lines_skipped"] >= 3


def test_discover_shards_and_receipt_sources_deduplicated_and_sorted(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    expected_shards = [
        ops_dir / "capability_ledger-2026-11.jsonl",
        ops_dir / "capability_ledger.2026-12.jsonl",
        ops_dir / f"{LEDGER_FILENAME}.2",
        ops_dir / f"{LEDGER_FILENAME}.1",
        ops_dir / LEDGER_FILENAME,
    ]
    for shard_path in expected_shards:
        _write_jsonl(shard_path, [])

    shards = discover_ledger_shards(ops_dir)
    assert {p.resolve() for p in shards} == {p.resolve() for p in expected_shards}
    assert len({p.resolve() for p in shards}) == len(shards)
    assert [str(p) for p in shards] == sorted(str(p) for p in shards)

    _write_json(ops_dir / "exec_receipts" / "b.json", {"ok": True})
    _write_json(ops_dir / "exec_receipts" / "a.json", {"ok": True})
    _write_jsonl(ops_dir / "exec_receipts.jsonl.1", [])
    _write_jsonl(ops_dir / "exec_receipts.jsonl", [])

    sources = discover_exec_receipt_sources(ops_dir)
    assert len(sources) == 4
    assert len({p.resolve() for p in sources}) == 4
    assert [str(p) for p in sources] == sorted(str(p) for p in sources)


def test_mcp_octopus_ledger_report_enriches_summary_and_preserves_fields(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / LEDGER_FILENAME,
        [
            {
                "organ_id": "organ_alpha",
                "event_type": "effective",
                "effective": True,
                "tokens_saved_est": 500,
                "latency_saved_ms": 110.0,
                "cost_usd_saved": 0.0015,
            }
        ],
    )
    _write_jsonl(
        ops_dir / f"{LEDGER_FILENAME}.1",
        [
            {
                "organ_id": "organ_beta",
                "event_type": "effective",
                "effective": True,
                "tokens_saved_est": 300,
                "latency_saved_ms": 70.0,
                "cost_usd_saved": 0.0009,
            }
        ],
    )

    response = call_octopus_ledger_tool("octopus_ledger_report", {}, repo_root=tmp_path)
    assert "summary" in response
    assert "recent_events" in response
    assert "savings_attribution" in response

    summary = response["summary"]
    attrib = response["savings_attribution"]
    totals = attrib["totals"]

    assert "total_events" in summary
    assert summary["tokens_saved_est"] >= 800
    assert summary["latency_saved_ms"] >= 180.0
    assert summary["cost_usd_saved"] > 0.0
    assert summary["shards_scanned"] == 2
    assert totals["tokens_saved_est"] == 800
    assert totals["latency_saved_ms"] == 180.0
    assert totals["cost_usd_saved"] > 0.0


def test_filter_by_organ_id_in_attribution_and_mcp_report(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / LEDGER_FILENAME,
        [
            {
                "organ_id": "organ_alpha",
                "event_type": "effective",
                "effective": True,
                "tokens_saved_est": 400,
                "latency_saved_ms": 100.0,
                "cost_usd_saved": 0.0012,
            },
            {
                "organ_id": "organ_beta",
                "event_type": "effective",
                "effective": True,
                "tokens_saved_est": 900,
                "latency_saved_ms": 250.0,
                "cost_usd_saved": 0.0027,
            },
        ],
    )

    filtered = compute_capability_savings_attribution(ops_dir, organ_id="organ_alpha")
    assert filtered["totals"]["tokens_saved_est"] == 400
    assert filtered["totals"]["latency_saved_ms"] == 100.0
    assert "organ_alpha" in filtered["by_organ"]
    assert "organ_beta" not in filtered["by_organ"]

    report = call_octopus_ledger_tool(
        "octopus_ledger_report",
        {"organ_id": "organ_alpha"},
        repo_root=tmp_path,
    )
    assert report["savings_attribution"]["totals"]["tokens_saved_est"] == 400
    assert report["summary"]["tokens_saved_est"] >= 400
    assert "organ_alpha" in report["savings_attribution"]["by_organ"]
    assert "organ_beta" not in report["savings_attribution"]["by_organ"]
