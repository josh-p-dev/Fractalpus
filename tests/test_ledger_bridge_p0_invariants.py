"""Behavioral tests for capability ledger P0 invariants (#6619)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.ledger_bridge import summarize_capability_ledger


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )


def test_envelope_redact_coalesced_symmetrically_across_all_three_states(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "capability_ledger.jsonl"
    receipts = tmp_path / "execution_receipts.jsonl"
    rows: list[dict[str, Any]] = []
    for i in range(5):
        for state in ("invoked", "executed", "effective"):
            rows.append(
                {
                    "capability_id": "fractalpus.comms.envelope",
                    "phase": "envelope_redact",
                    "state": state,
                    "execution_id": f"exec-env-{i}",
                    "provenance": "live_execution",
                    "detail": {"verified": True} if state == "effective" else {},
                }
            )
    _write_jsonl(ledger, rows)
    _write_jsonl(receipts, [])

    summary = summarize_capability_ledger(
        tmp_path,
        smartscripts=[],
        ledger_path=ledger,
        receipts_path=receipts,
    )
    counts = summary["counts"]
    assert counts["invoked"] == 1
    assert counts["executed"] == 1
    assert counts["effective"] == 1
    assert counts["effective"] <= counts["invoked"]
    assert summary["plumbing_rows_coalesced"] == 12
    bucket = summary["per_skill"]["fractalpus.comms.envelope"]
    assert bucket["invoked"] == 1
    assert bucket["executed"] == 1
    assert bucket["effective"] == 1


def test_composite_dedup_keys_preserve_multi_organ_same_execution_id(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "capability_ledger.jsonl"
    receipts = tmp_path / "execution_receipts.jsonl"
    shared_exec = "exec-shared-hook-1"
    shared_rcpt = "rcpt-shared-hook-1"
    rows = [
        {
            "capability_id": "oss_shield",
            "state": "invoked",
            "execution_id": shared_exec,
            "detail": {"receipt_id": shared_rcpt},
            "provenance": "live_execution",
        },
        {
            "capability_id": "oss_shield",
            "state": "executed",
            "execution_id": shared_exec,
            "detail": {"receipt_id": shared_rcpt},
            "provenance": "live_execution",
        },
        {
            "capability_id": "oss_shield",
            "state": "effective",
            "execution_id": shared_exec,
            "detail": {"receipt_id": shared_rcpt, "success": True, "verified": True},
            "provenance": "live_execution",
        },
        {
            "capability_id": "elegance_gate",
            "state": "invoked",
            "execution_id": shared_exec,
            "detail": {"receipt_id": shared_rcpt},
            "provenance": "live_execution",
        },
        {
            "capability_id": "elegance_gate",
            "state": "executed",
            "execution_id": shared_exec,
            "detail": {"receipt_id": shared_rcpt},
            "provenance": "live_execution",
        },
        {
            "capability_id": "elegance_gate",
            "state": "effective",
            "execution_id": shared_exec,
            "detail": {"receipt_id": shared_rcpt, "success": True, "verified": True},
            "provenance": "live_execution",
        },
        {
            "capability_id": "anti_sandbag_auditor",
            "state": "invoked",
            "execution_id": shared_exec,
            "detail": {"receipt_id": shared_rcpt},
            "provenance": "live_execution",
        },
        {
            "capability_id": "anti_sandbag_auditor",
            "state": "executed",
            "execution_id": shared_exec,
            "detail": {"receipt_id": shared_rcpt},
            "provenance": "live_execution",
        },
        {
            "capability_id": "anti_sandbag_auditor",
            "state": "effective",
            "execution_id": shared_exec,
            "detail": {"receipt_id": shared_rcpt, "success": True, "verified": True},
            "provenance": "live_execution",
        },
    ]
    _write_jsonl(ledger, rows)
    _write_jsonl(receipts, [])

    summary = summarize_capability_ledger(
        tmp_path,
        smartscripts=[],
        ledger_path=ledger,
        receipts_path=receipts,
    )
    assert summary["counts"]["invoked"] == 3
    assert summary["counts"]["executed"] == 3
    assert summary["counts"]["effective"] == 3
    for organ in ("oss_shield", "elegance_gate", "anti_sandbag_auditor"):
        bucket = summary["per_skill"][organ]
        assert bucket["invoked"] == 1
        assert bucket["executed"] == 1
        assert bucket["effective"] == 1
        assert bucket["effective"] <= bucket["invoked"]


def test_log_rotation_stitches_prev_jsonl_and_invalidates_cache(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "capability_ledger.jsonl"
    prev_ledger = tmp_path / "capability_ledger.prev.jsonl"
    receipts = tmp_path / "execution_receipts.jsonl"

    _write_jsonl(
        ledger,
        [
            {
                "capability_id": "organ_a",
                "state": "invoked",
                "execution_id": "ex-2",
                "provenance": "live_execution",
            },
            {
                "capability_id": "organ_a",
                "state": "effective",
                "execution_id": "ex-2",
                "detail": {"success": True, "verified": True},
                "provenance": "live_execution",
            },
        ],
    )
    _write_jsonl(receipts, [])

    before = summarize_capability_ledger(
        tmp_path,
        smartscripts=[],
        ledger_path=ledger,
        receipts_path=receipts,
    )
    assert before["counts"]["invoked"] == 1
    assert before["counts"]["effective"] == 1

    # Add rotated .prev.jsonl with earlier window entries; cache key must invalidate.
    _write_jsonl(
        prev_ledger,
        [
            {
                "capability_id": "organ_a",
                "state": "invoked",
                "execution_id": "ex-1",
                "provenance": "live_execution",
            },
            {
                "capability_id": "organ_a",
                "state": "effective",
                "execution_id": "ex-1",
                "detail": {"success": True, "verified": True},
                "provenance": "live_execution",
            },
        ],
    )

    after = summarize_capability_ledger(
        tmp_path,
        smartscripts=[],
        ledger_path=ledger,
        receipts_path=receipts,
    )
    assert after["counts"]["invoked"] == 2
    assert after["counts"]["effective"] == 2
    assert after["counts"]["effective"] <= after["counts"]["invoked"]
    assert after["per_skill"]["organ_a"]["invoked"] == 2
    assert after["per_skill"]["organ_a"]["effective"] == 2
