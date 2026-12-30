"""Acceptance tests for Issue #4851:

1. Cascade telemetry reports canonical ``provenance`` (``PROVENANCE_LIVE``) across
   all four tiers (``s0_blood``, ``s1_jev``, ``s2a_openrouter``, ``s2b_swarm``) and
   at the top level of ``collect_cascade_telemetry``.
2. ``collect_cost_arbitrage`` surfaces live S2 ``:floor`` totals in both
   ``s2_floor`` and ``sources["openrouter_s2"]`` via JSONL receipts and via the
   SQLite ``daily_embedded_llm`` fallback, without double-counting when both exist.
3. ``hooks/fractal_topology_guard.py`` accurately resolves an ``L1`` caller when
   the shift card lives in ``<ws_root>/.ops/shifts/<cid>.json`` OR in an external
   ops root (``FRACTALPUS_OPS_DIR``) while local ``.ops/shifts/`` only contains
   ``.staleness.json`` — never misattributing ``L0``.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import DEFAULT_DAILY_EMBEDDED_LLM_SCOPE
from fractalpus.cascade.telemetry import CASCADE_TIERS, collect_cascade_telemetry
from fractalpus.cost_arbitrage import (
    OPENROUTER_S2_FLOOR_MODEL,
    collect_cost_arbitrage,
)
from fractalpus.effective_work import PROVENANCE_LIVE, VALID_PROVENANCES
from hooks import fractal_topology_guard as guard

_NOW = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
_NOW_ISO = "2026-12-30T11:55:00Z"


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")


def _create_budget_db(db_path: Path, rows: list[tuple[Any, ...]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE reservations (
                reservation_id TEXT PRIMARY KEY,
                scope_key TEXT NOT NULL,
                state TEXT NOT NULL,
                estimated_usd REAL NOT NULL DEFAULT 0.0,
                actual_usd REAL,
                committed_at TEXT,
                created_at TEXT
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO reservations (
                reservation_id, scope_key, state, estimated_usd, actual_usd, committed_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def test_cascade_telemetry_canonical_provenance_all_tiers(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _write_jsonl(
        ops / "blood_invocations.jsonl",
        [
            {
                "event": "blood_invoke",
                "status": "ok",
                "ts_utc": _NOW_ISO,
                "latency_ms": 12.5,
                "tokens_saved_est": 400,
                "cost_usd_saved_est": 0.004,
            }
        ],
    )
    _write_jsonl(
        ops / "jev_receipts.jsonl",
        [
            {
                "call_id": "jev-1",
                "ts_utc": _NOW_ISO,
                "status": "ok",
                "cost_usd_est": 0.0012,
                "latency_ms": 85.0,
                "cache_hit": False,
            }
        ],
    )
    _write_jsonl(
        ops / "openrouter_receipts.jsonl",
        [
            {
                "call_id": "or-1",
                "ts_utc": _NOW_ISO,
                "model": OPENROUTER_S2_FLOOR_MODEL,
                "provider": "openrouter",
                "cost_usd": 0.0025,
                "cache_savings_usd": 0.0005,
                "cache_hit": True,
                "latency_ms": 210.0,
            }
        ],
    )
    _write_jsonl(
        ops / "decision_ledger.jsonl",
        [
            {
                "event": "dispatch",
                "ts_utc": _NOW_ISO,
                "decision": "delegate",
                "token_cost_usd": 0.01,
            }
        ],
    )

    report = collect_cascade_telemetry(tmp_path, since="24h", now=_NOW)

    assert report["provenance"] == PROVENANCE_LIVE
    assert report["provenance"] in VALID_PROVENANCES
    assert isinstance(report.get("field_provenance"), dict)
    for tier in CASCADE_TIERS:
        tier_payload = report["tiers"][tier]
        assert tier_payload["provenance"] == PROVENANCE_LIVE, f"unexpected provenance for {tier}"
        assert tier_payload["provenance"] in VALID_PROVENANCES


def test_cost_arbitrage_s2_floor_jsonl_receipts(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _write_jsonl(
        ops / "openrouter_receipts.jsonl",
        [
            {
                "ts_utc": _NOW_ISO,
                "model": OPENROUTER_S2_FLOOR_MODEL,
                "provider": "openrouter",
                "cost_usd": 0.003,
                "cache_savings_usd": 0.001,
                "cache_hit": True,
            },
            {
                "ts_utc": _NOW_ISO,
                "model": OPENROUTER_S2_FLOOR_MODEL,
                "provider": "openrouter",
                "cost_usd": 0.004,
                "cache_savings_usd": 0.0,
                "cache_hit": False,
            },
        ],
    )

    report = collect_cost_arbitrage(tmp_path, since="24h", now=_NOW)
    s2_floor = report["s2_floor"]
    or_src = report["sources"]["openrouter_s2"]

    assert s2_floor["observed"] is True
    assert s2_floor["source"] == "jsonl"
    assert s2_floor["model"] == OPENROUTER_S2_FLOOR_MODEL
    assert s2_floor["events"] == 2
    assert s2_floor["spend_usd"] == pytest.approx(0.007)
    assert s2_floor["cache_savings_usd"] == pytest.approx(0.001)
    assert s2_floor["cache_hits"] == 1
    assert or_src["events"] == 2
    assert or_src["spend_usd"] == pytest.approx(0.007)


def test_cost_arbitrage_s2_floor_sqlite_fallback_and_no_double_count(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _create_budget_db(
        ops / "budget_ledger.db",
        [
            (
                "res-1",
                DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
                "committed",
                0.01,
                0.005,
                _NOW_ISO,
                _NOW_ISO,
            ),
            (
                "res-2",
                DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
                "reserved",
                0.02,
                None,
                None,
                _NOW_ISO,
            ),
        ],
    )

    # Fallback path: no OpenRouter JSONL receipts present.
    fallback_report = collect_cost_arbitrage(tmp_path, since="24h", now=_NOW)
    assert fallback_report["s2_floor"]["observed"] is True
    assert fallback_report["s2_floor"]["source"] == "sqlite_fallback"
    assert fallback_report["s2_floor"]["events"] == 1
    assert fallback_report["s2_floor"]["spend_usd"] == pytest.approx(0.005)
    assert fallback_report["sources"]["openrouter_s2"]["events"] == 1
    assert fallback_report["sources"]["openrouter_s2"]["spend_usd"] == pytest.approx(0.005)

    # Once JSONL receipts exist, SQLite fallback must NOT double-count.
    _write_jsonl(
        ops / "openrouter_receipts.jsonl",
        [
            {
                "ts_utc": _NOW_ISO,
                "model": OPENROUTER_S2_FLOOR_MODEL,
                "provider": "openrouter",
                "cost_usd": 0.002,
                "cache_hit": False,
            }
        ],
    )
    jsonl_report = collect_cost_arbitrage(tmp_path, since="24h", now=_NOW)
    assert jsonl_report["s2_floor"]["source"] == "jsonl"
    assert jsonl_report["s2_floor"]["events"] == 1
    assert jsonl_report["s2_floor"]["spend_usd"] == pytest.approx(0.002)
    assert jsonl_report["sources"]["openrouter_s2"]["events"] == 1
    assert jsonl_report["sources"]["openrouter_s2"]["spend_usd"] == pytest.approx(0.002)


def test_topology_guard_resolves_l1_from_local_shift_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conv_id = "conv-l1-local-4851"
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    monkeypatch.delenv("FRACTALPUS_SPILLOVER_OPS_DIR", raising=False)

    shift_card = tmp_path / ".ops" / "shifts" / f"{conv_id}.json"
    shift_card.parent.mkdir(parents=True, exist_ok=True)
    shift_card.write_text(
        json.dumps({"conversation_id": conv_id, "level": "L1"}),
        encoding="utf-8",
    )

    payload = {
        "workspacePaths": [str(tmp_path)],
        "conversation_id": conv_id,
    }
    level = guard._resolve_effective_caller_level(payload, tmp_path)
    assert level == "L1"

    response = guard.handle_payload(payload)
    serialized = json.dumps(response)
    assert "L0 |" not in serialized
    assert "L0" not in serialized or "L1" in serialized


def test_topology_guard_resolves_l1_from_external_ops_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conv_id = "conv-l1-external-4851"
    ws_root = tmp_path / "repo"
    local_shifts = ws_root / ".ops" / "shifts"
    local_shifts.mkdir(parents=True, exist_ok=True)
    (local_shifts / ".staleness.json").write_text("{}", encoding="utf-8")

    external_ops = tmp_path / "external-ops"
    ext_card = external_ops / "shifts" / f"{conv_id}.json"
    ext_card.parent.mkdir(parents=True, exist_ok=True)
    ext_card.write_text(
        json.dumps({"conversation_id": conv_id, "level": "L1"}),
        encoding="utf-8",
    )

    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(external_ops))
    monkeypatch.delenv("FRACTALPUS_SPILLOVER_OPS_DIR", raising=False)

    payload = {
        "workspacePaths": [str(ws_root)],
        "conversation_id": conv_id,
    }
    level = guard._resolve_effective_caller_level(payload, ws_root)
    assert level == "L1"

    response = guard.handle_payload(payload)
    serialized = json.dumps(response)
    assert "L0 |" not in serialized
    assert "L0" not in serialized or "L1" in serialized
