"""Tests for UW-2 (#6901 / #5999): telemetry blind spots, Windows ergonomics, and PS5.1 hygiene."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from fractalpus.feedback.collector import (
    check_ghost_hands_import_hygiene,
    check_ps51_herestring_safety,
    collect_ops_signals,
    get_load_average_safe,
)
from fractalpus.routing.decision_ledger import (
    record_decision_contract,
    record_decision_effect,
    record_routing_ledger_outcome,
)
from fractalpus.stigmergic_board.pheromone import Pheromone


def test_decision_ledger_resolves_conversation_id_precedence(
    tmp_path: Path, monkeypatch: object
) -> None:
    mp = monkeypatch  # type: ignore[assignment]
    ledger = tmp_path / "decision_ledger.jsonl"
    routing = tmp_path / "routing_ledger.jsonl"

    mp.setenv("FRACTALPUS_CONVERSATION_ID", "env-primary-cid")
    mp.setenv("FRACTALPUS_CID", "env-fallback-cid")
    mp.setenv("CONVERSATION_ID", "env-last-cid")

    # 1. Explicit arg wins
    c1 = record_decision_contract(
        decision_id="dec-1",
        conversation_id="explicit-cid",
        metadata={"conversation_id": "meta-cid"},
        ledger_path=ledger,
    )
    assert c1["conversation_id"] == "explicit-cid"

    # 2. metadata.conversation_id wins over env
    e1 = record_decision_effect(
        decision_id="dec-1",
        ci_passed=True,
        metadata={"conversation_id": "meta-cid"},
        ledger_path=ledger,
    )
    assert e1["conversation_id"] == "meta-cid"

    # 3. Env var fallback works when arg and metadata omit it
    r1 = record_routing_ledger_outcome(
        source="unit-test",
        passed=True,
        ledger_path=routing,
    )
    assert r1["conversation_id"] == "env-primary-cid"

    # 4. Secondary env vars
    mp.delenv("FRACTALPUS_CONVERSATION_ID", raising=False)
    r2 = record_routing_ledger_outcome(
        source="unit-test",
        passed=True,
        ledger_path=routing,
    )
    assert r2["conversation_id"] == "env-fallback-cid"


def test_pheromone_to_dict_includes_accurate_valid_from_utc() -> None:
    ts = time.time()
    expected = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    ph = Pheromone.create(
        kind="repel",
        scope="tests/uw2",
        summary="verify valid_from_utc matches created_at",
        created_at=ts,
    )
    payload = ph.to_dict()
    assert payload["valid_from_utc"] == expected
    assert payload["valid_from_utc"].endswith("Z")


def test_collect_ops_signals_reads_capability_ledger_json_and_jsonl(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "capability_ledger.json").write_text(
        json.dumps({"entries_count": 12, "tokens_saved": 4200, "estimated_usd_saved": 0.125}),
        encoding="utf-8",
    )
    signals = collect_ops_signals(tmp_path)
    cap = signals["capability_ledger"]
    assert cap["present"] is True
    assert cap["entries_count"] == 12
    assert cap["tokens_saved"] == 4200
    assert cap["estimated_usd_saved"] == 0.125

    (ops / "capability_ledger.json").unlink()
    (ops / "capability_ledger.jsonl").write_text(
        json.dumps({"tokens_saved": 100, "usd_saved": 0.01})
        + "\n"
        + json.dumps({"tokens_saved": 250, "usd_saved": 0.02})
        + "\n",
        encoding="utf-8",
    )
    signals_jsonl = collect_ops_signals(tmp_path)
    cap_jsonl = signals_jsonl["capability_ledger"]
    assert cap_jsonl["present"] is True
    assert cap_jsonl["entries_count"] == 2
    assert cap_jsonl["tokens_saved"] == 350
    assert cap_jsonl["estimated_usd_saved"] == 0.03


def test_get_load_average_safe_handles_missing_attribute() -> None:
    with mock.patch.object(os, "getloadavg", side_effect=AttributeError("unsupported"), create=True):
        assert get_load_average_safe() is None


def test_check_ghost_hands_import_hygiene_returns_structured_dict() -> None:
    result = check_ghost_hands_import_hygiene()
    assert result["module"] == "ghost_hands"
    assert isinstance(result["available"], bool)
    assert result["error"] is None or isinstance(result["error"], str)


def test_check_ps51_herestring_safety_detects_bad_patterns() -> None:
    good = '$msg = @"\nhello\n"@\n'
    assert check_ps51_herestring_safety(good) == {"safe": True, "issues": []}

    indented = '$msg = @"\nhello\n  "@\n'
    res_indented = check_ps51_herestring_safety(indented)
    assert res_indented["safe"] is False
    assert any("indented" in item for item in res_indented["issues"])

    unclosed = "$msg = @'\nhello\n"
    res_unclosed = check_ps51_herestring_safety(unclosed)
    assert res_unclosed["safe"] is False
    assert any("unclosed" in item for item in res_unclosed["issues"])
