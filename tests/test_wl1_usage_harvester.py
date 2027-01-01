"""Behavioral tests for the unified multi-source usage harvester."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.telemetry.usage_harvester import (
    MEASUREMENT_ESTIMATED,
    MEASUREMENT_MEASURED,
    SOURCE_ANTIGRAVITY_TRANSCRIPT,
    SOURCE_CAPABILITY_LEDGER,
    SOURCE_JEV_RECEIPTS,
    SOURCE_OPENROUTER_DEEPSEEK,
    SOURCE_PEER_REVIEW,
    HarvestPaths,
    harvest_usage,
    write_harvest_outputs,
)
from scripts.config_loader import (
    MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
    MODEL_SLUG_GPT_6_3_ASTRA,
    MODEL_SLUG_JEV_1_16_0,
)


def _write_jsonl(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_harvest_all_sources_and_write_deterministic_outputs(tmp_path: Path) -> None:
    pricing_path = tmp_path / "pricing_snapshot.json"
    pricing_path.write_text(
        json.dumps(
            {
                "pricing_snapshot_date": "2026-12-31",
                "currency": "USD",
                "models": {
                    MODEL_SLUG_GEMINI_HELIUM_MEDIUM: {
                        "input_per_1m_usd": 1.0,
                        "output_per_1m_usd": 2.0,
                    },
                    MODEL_SLUG_GPT_6_3_ASTRA: {
                        "input_per_1m_usd": 5.0,
                        "output_per_1m_usd": 10.0,
                    },
                    MODEL_SLUG_JEV_1_16_0: {
                        "per_call_usd": 0.001,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    transcript = _write_jsonl(
        tmp_path / "transcript.jsonl",
        [
            json.dumps(
                {
                    "id": "t1",
                    "timestamp": "2026-12-31T00:00:01Z",
                    "model": MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
                    "input_tokens": 1000,
                    "output_tokens": 500,
                }
            ),
            json.dumps(
                {
                    "id": "t2",
                    "timestamp": "2026-12-31T00:00:02Z",
                    "model": "unpriced-model-x",
                    "prompt": "hello world",
                    "response": "response text here",
                }
            ),
            "{not-valid-json",
        ],
    )
    peer_review = _write_jsonl(
        tmp_path / "peer_review_ledger.jsonl",
        [
            json.dumps(
                {
                    "review_id": "pr1",
                    "timestamp": "2026-12-31T00:01:00Z",
                    "model": MODEL_SLUG_GPT_6_3_ASTRA,
                    "input_tokens": 2000,
                    "output_tokens": 1000,
                }
            ),
        ],
    )
    openrouter = _write_jsonl(
        tmp_path / "openrouter.jsonl",
        [
            json.dumps(
                {
                    "id": "or1",
                    "timestamp": "2026-12-31T00:02:00Z",
                    "model": "deepseek/deepseek-v4.1",
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "cost": 0.0042},
                }
            ),
        ],
    )
    jev = _write_jsonl(
        tmp_path / "jev_receipts.jsonl",
        [
            json.dumps(
                {
                    "receipt_id": "j1",
                    "timestamp": "2026-12-31T00:03:00Z",
                    "model": MODEL_SLUG_JEV_1_16_0,
                    "input_tokens": 100,
                    "output_tokens": 10,
                }
            ),
        ],
    )
    capabilities = _write_jsonl(
        tmp_path / "capability_ledger.jsonl",
        [
            json.dumps({"id": "c1", "capability": "blood-check", "timestamp": "2026-12-31T00:04:00Z"}),
            json.dumps({"id": "c2", "capability": "py-lint", "timestamp": "2026-12-31T00:04:01Z"}),
        ],
    )

    paths = HarvestPaths(
        transcripts=(transcript,),
        peer_review_ledger=peer_review,
        openrouter_receipts=(openrouter,),
        jev_receipts=jev,
        capability_ledger=capabilities,
    )
    ledger, events = harvest_usage(paths, pricing_path)

    assert ledger["pricing_snapshot_date"] == "2026-12-31"
    assert ledger["total_events"] == 7
    assert ledger["measured_events"] == 6
    assert ledger["estimated_events"] == 1
    assert ledger["unpriced_events"] == 1
    assert ledger["zero_cost_events"] == 2
    assert ledger["skipped_lines"][SOURCE_ANTIGRAVITY_TRANSCRIPT] == 1
    assert ledger["total_skipped_lines"] == 1
    assert SOURCE_PEER_REVIEW in ledger["by_source"]
    assert SOURCE_OPENROUTER_DEEPSEEK in ledger["by_source"]
    assert SOURCE_JEV_RECEIPTS in ledger["by_source"]
    assert SOURCE_CAPABILITY_LEDGER in ledger["by_source"]

    unpriced = next(e for e in events if e["record_id"] == "t2")
    assert unpriced["unpriced"] is True
    assert unpriced["cost_usd"] is None
    assert unpriced["measurement_basis"] == MEASUREMENT_ESTIMATED

    measured = next(e for e in events if e["record_id"] == "t1")
    assert measured["unpriced"] is False
    assert measured["measurement_basis"] == MEASUREMENT_MEASURED
    assert measured["cost_usd"] == 0.002

    ledger_path, events_path = write_harvest_outputs(tmp_path / "out", ledger, events)
    assert ledger_path.exists()
    assert events_path.exists()

    written_events = [
        json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line
    ]
    assert len(written_events) == 7

    # Deterministic repeat run produces byte-identical outputs.
    ledger2, events2 = harvest_usage(paths, pricing_path)
    ledger_path2, events_path2 = write_harvest_outputs(tmp_path / "out2", ledger2, events2)
    assert ledger_path.read_text(encoding="utf-8") == ledger_path2.read_text(encoding="utf-8")
    assert events_path.read_text(encoding="utf-8") == events_path2.read_text(encoding="utf-8")


def test_missing_and_empty_files_do_not_crash(tmp_path: Path) -> None:
    empty_file = tmp_path / "empty.jsonl"
    empty_file.write_text("", encoding="utf-8")

    paths = HarvestPaths(
        transcripts=(tmp_path / "missing.jsonl", empty_file),
        peer_review_ledger=tmp_path / "missing_peer.jsonl",
        openrouter_receipts=(tmp_path / "missing_or.jsonl",),
        jev_receipts=tmp_path / "missing_jev.jsonl",
        capability_ledger=tmp_path / "missing_cap.jsonl",
    )
    ledger, events = harvest_usage(paths, {"pricing_snapshot_date": "2026-12-31", "models": {}})

    assert events == []
    assert ledger["total_events"] == 0
    assert ledger["total_cost_usd"] == 0.0
    assert ledger["measured_share"] == 0.0
    assert ledger["estimated_share"] == 0.0
    assert ledger["zero_cost_local_share"] == 0.0
    assert ledger["total_skipped_lines"] == 0


def test_scorecard_cmd_harvest_pricing_live_entrypoint(tmp_path: Path, capsys: object) -> None:
    import argparse

    from fractalpus.commands.scorecard_cmd import cmd_scorecard

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    _write_jsonl(
        ops_dir / "capability_ledger.jsonl",
        [json.dumps({"id": "cap-1", "capability": "blood-check", "timestamp": "2026-12-31T00:05:00Z"})],
    )
    pricing_path = tmp_path / "pricing.json"
    pricing_path.write_text(
        json.dumps({"pricing_snapshot_date": "2026-12-31", "models": {}}),
        encoding="utf-8",
    )

    args = argparse.Namespace(repo=str(tmp_path), json=True, harvest_pricing=str(pricing_path))
    rc = cmd_scorecard(args)
    assert rc == 0
    captured = capsys.readouterr()  # type: ignore[union-attr]
    payload = json.loads(captured.out)
    assert payload["pricing_snapshot_date"] == "2026-12-31"
    assert payload["total_events"] == 1
    assert payload["zero_cost_events"] == 1
