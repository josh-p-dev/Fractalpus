"""Behavioral tests for ticket #4614: 4-system adaptive cascade telemetry, ROI, and CLI."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import (
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
    DEFAULT_DAILY_JEV_SCOPE,
    DEFAULT_DOGFOOD_RUN_SCOPE,
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.cascade import (
    CASCADE_SCHEMA_VERSION,
    CASCADE_TIERS,
    VALID_SINCE_WINDOWS,
    collect_cascade_telemetry,
)
from fractalpus.cli import main as cli_main
from fractalpus.cost import (
    DEFAULT_COUNTERFACTUAL_ASSUMPTIONS,
    ROI_SCHEMA_VERSION,
    compute_cascade_roi,
    format_cascade_cost_summary,
)
from fractalpus.cost_arbitrage import SCHEMA_VERSION as COST_ARBITRAGE_SCHEMA_VERSION
from fractalpus.jev_receipt_lock import compute_receipt_hash

_GENESIS_PREV_SHA256 = "0" * 64
_REF_NOW = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _write_jsonl(path: Path, rows: list[dict[str, Any] | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for row in rows:
        if isinstance(row, str):
            lines.append(row)
        else:
            lines.append(json.dumps(row))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _create_budget_ledger_db(
    db_path: Path,
    reservations: list[dict[str, Any]],
    window_spend: list[tuple[str, str, str]] = (),
) -> None:
    """Create a real SQLite budget_ledger.db matching fractalpus/budget/ledger.py schema."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS scope_caps (
                scope_key TEXT PRIMARY KEY,
                cap_usd TEXT NOT NULL,
                window_seconds TEXT
            );
            CREATE TABLE IF NOT EXISTS reservations (
                reservation_id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                window_id TEXT NOT NULL,
                estimated_usd TEXT NOT NULL,
                actual_usd TEXT,
                overage_usd TEXT,
                refund_usd TEXT,
                state TEXT NOT NULL CHECK(state IN ('RESERVED','COMMITTED','ROLLED_BACK','EXPIRED')),
                lease_ttl_s REAL NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                committed_at REAL,
                rolled_back_at REAL,
                expired_at REAL,
                rollback_reason TEXT,
                owner_pid INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_reservations_scope_window_state
                ON reservations(scope_key, window_id, state);
            CREATE INDEX IF NOT EXISTS idx_reservations_state_expires
                ON reservations(state, expires_at);
            CREATE TABLE IF NOT EXISTS window_spend (
                scope_key TEXT NOT NULL,
                window_id TEXT NOT NULL,
                spent_usd TEXT NOT NULL,
                PRIMARY KEY (scope_key, window_id)
            );
            CREATE TABLE IF NOT EXISTS ledger_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        for row in reservations:
            conn.execute(
                """
                INSERT INTO reservations (
                    reservation_id, agent_id, scope_key, window_id,
                    estimated_usd, actual_usd, overage_usd, refund_usd,
                    state, lease_ttl_s, created_at, expires_at,
                    committed_at, rolled_back_at, expired_at, rollback_reason, owner_pid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["reservation_id"],
                    row.get("agent_id", "agent-1"),
                    row["scope_key"],
                    row.get("window_id", "w:1"),
                    str(row.get("estimated_usd", "0.01")),
                    None if row.get("actual_usd") is None else str(row["actual_usd"]),
                    str(row.get("overage_usd", "0")),
                    str(row.get("refund_usd", "0")),
                    row.get("state", "COMMITTED"),
                    float(row.get("lease_ttl_s", 60.0)),
                    float(row["created_at"]),
                    float(row.get("expires_at", row["created_at"] + 60.0)),
                    row.get("committed_at"),
                    row.get("rolled_back_at"),
                    row.get("expired_at"),
                    row.get("rollback_reason"),
                    row.get("owner_pid"),
                ),
            )
        for scope_key, window_id, spent_usd in window_spend:
            conn.execute(
                "INSERT INTO window_spend (scope_key, window_id, spent_usd) VALUES (?, ?, ?)",
                (scope_key, window_id, str(spent_usd)),
            )
        conn.commit()
    finally:
        conn.close()


def _chain_jev_receipts(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    prev_hash = _GENESIS_PREV_SHA256
    chained: list[dict[str, Any]] = []
    for raw in records:
        rec = dict(raw)
        rec["prev_receipt_sha256"] = prev_hash
        rec_hash = compute_receipt_hash(rec)
        rec["receipt_sha256"] = rec_hash
        prev_hash = rec_hash
        chained.append(rec)
    return chained


def test_empty_repo_is_unobserved_with_zero_metrics(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    telemetry = collect_cascade_telemetry(tmp_path, since="all", now=_REF_NOW)
    assert telemetry["schema_version"] == CASCADE_SCHEMA_VERSION
    assert telemetry["observed"] is False
    assert tuple(telemetry["tiers"].keys()) == CASCADE_TIERS
    for tier_key in CASCADE_TIERS:
        assert telemetry["tiers"][tier_key]["observed"] is False

    roi = compute_cascade_roi(telemetry)
    assert roi["schema_version"] == ROI_SCHEMA_VERSION
    assert roi["observed"] is False
    assert roi["measured"]["total_calls"] == 0
    assert roi["measured"]["realized_spend_usd"] == 0.0
    assert roi["counterfactual_baseline"]["baseline_usd"] == 0.0
    assert roi["counterfactual_baseline"]["baseline_tokens_est"] == 0
    assert roi["counterfactual_baseline"]["baseline_latency_ms_est"] == 0.0
    assert roi["delta"]["usd_saved"] == 0.0
    assert roi["delta"]["savings_pct"] == 0.0
    assert roi["delta"]["tokens_saved_est"] == 0
    assert roi["delta"]["latency_ms_saved_est"] == 0.0
    assert roi["delta"]["cascade_cost_multiplier"] == 0.0

    # CLI JSON backward compatibility
    rc = cli_main(["cost", "--json", "--repo", str(tmp_path)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == COST_ARBITRAGE_SCHEMA_VERSION
    assert payload["observed"] is False
    assert payload["usd_saved"] == 0.0
    assert payload["cache_hit_rate"] == 0.0
    assert payload["jev_calls"] == 0
    assert payload["s0_blood_zero_cost_calls"] == 0
    assert "jev_chain" in payload
    assert "totals" in payload
    assert "sources" in payload
    assert payload["cascade_telemetry"]["observed"] is False
    assert payload["roi"]["observed"] is False

    # CLI plain-English output
    rc_text = cli_main(["cost", "--repo", str(tmp_path)])
    assert rc_text == 0
    out_text = capsys.readouterr().out.lower()
    assert "unobserved" in out_text
    assert "no fabricated" in out_text


def test_all_four_tiers_dedupe_reconciliation_and_no_double_counting(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    t_recent = _REF_NOW - timedelta(hours=2)
    t_recent_2 = _REF_NOW - timedelta(hours=1)
    t_epoch = t_recent.timestamp()

    # --- s0_blood: prev + current capability_ledger with event_id dedupe,
    # paired invoked/started/start/pending skipped, degraded tracked, smartscript excluded
    _write_jsonl(
        ops / "capability_ledger.prev.jsonl",
        [
            {
                "event_id": "blood-evt-1",
                "kind": "native_blood",
                "capability_id": "blood.grep",
                "stage": "invoked",
                "ts_utc": _iso(t_recent),
            },
            {
                "event_id": "blood-evt-1-done",
                "kind": "native_blood",
                "capability_id": "blood.grep",
                "stage": "effective",
                "latency_ms": 10.0,
                "ts_utc": _iso(t_recent),
            },
            {
                "event_id": "blood-evt-2-done",
                "kind": "native_blood",
                "capability_id": "native_blood.ast",
                "stage": "effective",
                "latency_ms": 30.0,
                "ts_utc": _iso(t_recent),
            },
            {
                "event_id": "blood-evt-3-start",
                "kind": "native_blood",
                "capability_id": "blood.hash",
                "state": "started",
                "ts_utc": _iso(t_recent),
            },
            {
                "event_id": "blood-evt-4-pending",
                "kind": "native_blood",
                "capability_id": "blood.hash",
                "state": "pending",
                "ts_utc": _iso(t_recent),
            },
            {
                "event_id": "blood-evt-5-start2",
                "kind": "native_blood",
                "capability_id": "blood.hash",
                "state": "start",
                "ts_utc": _iso(t_recent),
            },
        ],
    )
    _write_jsonl(
        ops / "capability_ledger.jsonl",
        [
            # Duplicate event_id from prev ledger — must be deduped!
            {
                "event_id": "blood-evt-2-done",
                "kind": "native_blood",
                "capability_id": "native_blood.ast",
                "stage": "effective",
                "latency_ms": 30.0,
                "ts_utc": _iso(t_recent),
            },
            # Degraded terminal blood call
            {
                "event_id": "blood-evt-degraded",
                "kind": "native_blood",
                "capability_id": "blood.diff",
                "stage": "effective",
                "degraded": True,
                "latency_ms": 50.0,
                "ts_utc": _iso(t_recent_2),
            },
            # Fourth terminal blood call for meaningful p50/p95
            {
                "event_id": "blood-evt-4-done",
                "kind": "native_blood",
                "capability_id": "blood.index",
                "stage": "effective",
                "latency_ms": 100.0,
                "ts_utc": _iso(t_recent_2),
            },
            # SmartScript row — MUST NOT be double-counted into s0_blood.calls
            {
                "event_id": "ss-evt-1",
                "kind": "smartscript",
                "capability_id": "smartscript.fmt",
                "stage": "effective",
                "latency_ms": 5.0,
                "ts_utc": _iso(t_recent_2),
            },
        ],
    )

    # --- s1_jev: jev_receipts.jsonl with call_id dedupe and valid hash chain
    jev_raw = [
        {
            "schema_version": "jev_receipt.v1",
            "call_id": "jev-1",
            "model": HOSTED_JEV_MODEL_ID,
            "endpoint": HOSTED_JEV_ENDPOINT,
            "execution_mode": "hosted_api",
            "input_tokens": 1000,
            "output_tokens": 0,
            "cached_tokens": 0,
            "cache_hit": False,
            "realized_spend_usd": 0.000042,
            "cache_savings_usd": 0.0,
            "latency_ms": 120.0,
            "ts_utc": _iso(t_recent),
        },
        {
            "schema_version": "jev_receipt.v1",
            "call_id": "jev-2",
            "model": HOSTED_JEV_MODEL_ID,
            "endpoint": HOSTED_JEV_ENDPOINT,
            "execution_mode": "hosted_api",
            "input_tokens": 2000,
            "output_tokens": 0,
            "cached_tokens": 1000,
            "cache_hit": True,
            "realized_spend_usd": 0.000084,
            "cache_savings_usd": 0.000042,
            "latency_ms": 80.0,
            "ts_utc": _iso(t_recent_2),
        },
        # Duplicate call_id — must be deduped!
        {
            "schema_version": "jev_receipt.v1",
            "call_id": "jev-2",
            "model": HOSTED_JEV_MODEL_ID,
            "endpoint": HOSTED_JEV_ENDPOINT,
            "execution_mode": "hosted_api",
            "input_tokens": 2000,
            "output_tokens": 0,
            "cached_tokens": 1000,
            "cache_hit": True,
            "realized_spend_usd": 0.000084,
            "cache_savings_usd": 0.000042,
            "latency_ms": 80.0,
            "ts_utc": _iso(t_recent_2),
        },
    ]
    _write_jsonl(ops / "jev_receipts.jsonl", _chain_jev_receipts(jev_raw))

    # --- s2a_openrouter: JSONL + SQLite daily_embedded_llm (JSONL wins, no double count)
    _write_jsonl(
        ops / "openrouter" / "receipts.jsonl",
        [
            {
                "provider": "openrouter",
                "model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
                "input_tokens": 5000,
                "output_tokens": 1000,
                "cached_tokens": 2000,
                "cache_hit": True,
                "cost_usd": 0.0002,
                "cache_savings_usd": 0.00005,
                "latency_ms": 400.0,
                "ts_utc": _iso(t_recent),
            }
        ],
    )

    # --- s2b_swarm: decision_ledger.jsonl with NO token_cost_usd + SQLite org_bus with $0.0
    _write_jsonl(
        ops / "decision_ledger.jsonl",
        [
            {
                "decision_id": "dec-1",
                "event": "dispatch",
                "latency_ms": 250.0,
                "ts_utc": _iso(t_recent_2),
            }
        ],
    )

    # --- Real SQLite budget_ledger.db
    _create_budget_ledger_db(
        ops / "budget_ledger.db",
        reservations=[
            # daily_jev (3 committed, total 0.0002 — deliberately different from JSONL 2 / 0.000126 to test delta)
            {
                "reservation_id": "res-jev-1",
                "scope_key": DEFAULT_DAILY_JEV_SCOPE,
                "actual_usd": "0.00005",
                "state": "COMMITTED",
                "created_at": t_epoch,
                "committed_at": t_epoch,
            },
            {
                "reservation_id": "res-jev-2",
                "scope_key": DEFAULT_DAILY_JEV_SCOPE,
                "actual_usd": "0.00005",
                "state": "COMMITTED",
                "created_at": t_epoch,
                "committed_at": t_epoch,
            },
            {
                "reservation_id": "res-jev-3",
                "scope_key": DEFAULT_DAILY_JEV_SCOPE,
                "actual_usd": "0.0001",
                "state": "COMMITTED",
                "created_at": t_epoch,
                "committed_at": t_epoch,
            },
            # dogfood_run MIRRORING daily_jev (3 committed, total 0.0002)
            {
                "reservation_id": "res-dog-1",
                "scope_key": DEFAULT_DOGFOOD_RUN_SCOPE,
                "actual_usd": "0.00005",
                "state": "COMMITTED",
                "created_at": t_epoch,
                "committed_at": t_epoch,
            },
            {
                "reservation_id": "res-dog-2",
                "scope_key": DEFAULT_DOGFOOD_RUN_SCOPE,
                "actual_usd": "0.00005",
                "state": "COMMITTED",
                "created_at": t_epoch,
                "committed_at": t_epoch,
            },
            {
                "reservation_id": "res-dog-3",
                "scope_key": DEFAULT_DOGFOOD_RUN_SCOPE,
                "actual_usd": "0.0001",
                "state": "COMMITTED",
                "created_at": t_epoch,
                "committed_at": t_epoch,
            },
            # daily_embedded_llm (must NOT be summed with JSONL receipts!)
            {
                "reservation_id": "res-or-1",
                "scope_key": DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
                "actual_usd": "0.0015",
                "state": "COMMITTED",
                "created_at": t_epoch,
                "committed_at": t_epoch,
            },
            # org_bus ($0.0 actual_usd -> unmetered_counts_only)
            {
                "reservation_id": "res-bus-1",
                "scope_key": "org_bus",
                "actual_usd": "0.0",
                "state": "COMMITTED",
                "created_at": t_epoch,
                "committed_at": t_epoch,
            },
            {
                "reservation_id": "res-bus-exp",
                "scope_key": "org_bus",
                "actual_usd": None,
                "state": "EXPIRED",
                "created_at": t_epoch,
            },
        ],
    )

    jev_chain_stub = {"observed": True, "valid": True, "total_chained": 3, "verified_links": 3}
    telemetry = collect_cascade_telemetry(
        tmp_path, since="all", now=_REF_NOW, jev_chain=jev_chain_stub
    )
    assert telemetry["observed"] is True
    tiers = telemetry["tiers"]

    # s0_blood assertions
    s0 = tiers["s0_blood"]
    assert s0["observed"] is True
    assert s0["calls"] == 4  # blood-evt-1-done, 2-done (deduped), degraded, 4-done
    assert s0["degraded_calls"] == 1
    assert s0["smartscript_calls"] == 1  # NOT double-counted into calls
    assert s0["realized_spend_usd"] == 0.0
    assert s0["execution_mode"] == "local_native"
    assert s0["hosted"] is False
    assert s0["cost_metered"] is True
    assert s0["latency_ms"]["count"] == 4
    assert s0["latency_ms"]["p50"] > 0.0
    assert s0["latency_ms"]["p95"] >= s0["latency_ms"]["p50"]

    # s1_jev assertions
    s1 = tiers["s1_jev"]
    assert s1["observed"] is True
    assert s1["calls"] == 2  # jev-2 deduped
    assert s1["execution_mode"] == "hosted_api"
    assert s1["hosted"] is True
    assert s1["model"] == HOSTED_JEV_MODEL_ID
    assert s1["endpoint"] == HOSTED_JEV_ENDPOINT
    assert s1["input_tokens"] == 3000
    assert s1["cached_tokens"] == 1000
    assert s1["cache_hits"] == 1
    assert s1["cache_hit_rate"] == pytest.approx(0.5)
    assert s1["realized_spend_usd"] == pytest.approx(0.000126)
    assert s1["cache_savings_usd"] == pytest.approx(0.000042)
    assert s1["hash_chain"] == jev_chain_stub
    assert s1["budget_ledger"]["observed"] is True
    assert s1["budget_ledger"]["committed_count"] == 3
    assert s1["budget_ledger"]["actual_usd"] == pytest.approx(0.0002)

    # Reconciliation assertions
    rec = telemetry["reconciliation"]
    assert rec["budget_ledger_observed"] is True
    assert rec["budget_ledger_error"] in (None, "")
    assert rec["dogfood_run_mirrors_daily_jev"] is True
    assert rec["dogfood_run_committed_count"] == 3
    assert rec["dogfood_run_actual_usd"] == pytest.approx(0.0002)
    assert rec["jev_receipts_vs_daily_jev_call_delta"] == -1
    assert rec["jev_receipts_vs_daily_jev_usd_delta"] == pytest.approx(0.000126 - 0.0002)
    assert isinstance(rec["double_counting_prevented"], list)
    assert len(rec["double_counting_prevented"]) > 0

    # s2a_openrouter assertions (JSONL wins, SQLite NOT added)
    s2a = tiers["s2a_openrouter"]
    assert s2a["observed"] is True
    assert s2a["spend_source"] == "jsonl_receipts"
    assert s2a["model"] == OPENROUTER_DEEPSEEK_V41_1214_MODEL
    assert s2a["execution_mode"] == "hosted_api"
    assert s2a["hosted"] is True
    assert s2a["jsonl_calls"] == 1
    assert s2a["ledger_committed_calls"] == 1
    assert s2a["jsonl_spend_usd"] == pytest.approx(0.0002)
    assert s2a["ledger_spend_usd"] == pytest.approx(0.0015)
    assert s2a["realized_spend_usd"] == pytest.approx(0.0002)
    assert s2a["cache_savings_usd"] == pytest.approx(0.00005)

    # s2b_swarm assertions (unmetered counts only)
    s2b = tiers["s2b_swarm"]
    assert s2b["observed"] is True
    assert s2b["decision_ledger_events"] == 1
    assert s2b["bus_committed"] == 1
    assert s2b["bus_expired"] == 1
    assert s2b["calls"] == 2
    assert s2b["realized_spend_usd"] == 0.0
    assert s2b["cost_metered"] is False
    assert s2b["cost_status"] == "unmetered_counts_only"


def test_s2a_openrouter_sqlite_only_fallback_and_s2b_metered(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    t_epoch = (_REF_NOW - timedelta(hours=1)).timestamp()

    # No OpenRouter JSONL files — only SQLite daily_embedded_llm
    _create_budget_ledger_db(
        ops / "budget_ledger.db",
        reservations=[
            {
                "reservation_id": "res-or-only-1",
                "scope_key": DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
                "actual_usd": "0.0042",
                "state": "COMMITTED",
                "created_at": t_epoch,
                "committed_at": t_epoch,
            }
        ],
    )
    # decision_ledger with real token_cost_usd > 0 -> metered
    _write_jsonl(
        ops / "decision_ledger.jsonl",
        [
            {
                "decision_id": "dec-metered-1",
                "token_cost_usd": 0.025,
                "input_tokens": 1000,
                "output_tokens": 200,
                "ts_utc": _iso(_REF_NOW - timedelta(minutes=30)),
            }
        ],
    )

    telemetry = collect_cascade_telemetry(tmp_path, since="all", now=_REF_NOW)
    s2a = telemetry["tiers"]["s2a_openrouter"]
    assert s2a["observed"] is True
    assert s2a["spend_source"] == "budget_ledger_db"
    assert s2a["ledger_committed_calls"] == 1
    assert s2a["realized_spend_usd"] == pytest.approx(0.0042)

    s2b = telemetry["tiers"]["s2b_swarm"]
    assert s2b["observed"] is True
    assert s2b["cost_metered"] is True
    assert s2b["cost_status"] == "metered"
    assert s2b["realized_spend_usd"] == pytest.approx(0.025)


def test_corrupt_jsonl_and_corrupt_sqlite_resilience(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    _write_jsonl(
        ops / "capability_ledger.jsonl",
        [
            "{not valid json",
            '["a", "list"]',
            {
                "event_id": "ok-blood-1",
                "kind": "native_blood",
                "capability_id": "blood.ok",
                "stage": "effective",
                "ts_utc": _iso(_REF_NOW - timedelta(hours=1)),
            },
        ],
    )
    _write_jsonl(ops / "jev_receipts.jsonl", ["{broken jev line"])
    (ops / "budget_ledger.db").write_bytes(b"THIS IS NOT A VALID SQLITE DATABASE")

    telemetry = collect_cascade_telemetry(tmp_path, since="all", now=_REF_NOW)
    assert telemetry["observed"] is True
    assert telemetry["tiers"]["s0_blood"]["calls"] == 1
    assert telemetry["tiers"]["s1_jev"]["observed"] is False
    assert telemetry["reconciliation"]["budget_ledger_observed"] is False
    assert telemetry["reconciliation"]["budget_ledger_error"]


def test_since_filtering_uniform_across_jsonl_and_sqlite(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    t_1h = _REF_NOW - timedelta(hours=1)
    t_3d = _REF_NOW - timedelta(days=3)
    t_20d = _REF_NOW - timedelta(days=20)

    _write_jsonl(
        ops / "capability_ledger.jsonl",
        [
            {
                "event_id": "b-1h",
                "kind": "native_blood",
                "stage": "effective",
                "ts_utc": _iso(t_1h),
            },
            {
                "event_id": "b-3d",
                "kind": "native_blood",
                "stage": "effective",
                "ts_utc": _iso(t_3d),
            },
            {
                "event_id": "b-20d",
                "kind": "native_blood",
                "stage": "effective",
                "ts_utc": _iso(t_20d),
            },
        ],
    )
    _create_budget_ledger_db(
        ops / "budget_ledger.db",
        reservations=[
            {
                "reservation_id": "or-1h",
                "scope_key": DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
                "actual_usd": "0.001",
                "state": "COMMITTED",
                "created_at": t_1h.timestamp(),
                "committed_at": t_1h.timestamp(),
            },
            {
                "reservation_id": "or-3d",
                "scope_key": DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
                "actual_usd": "0.002",
                "state": "COMMITTED",
                "created_at": t_3d.timestamp(),
                "committed_at": t_3d.timestamp(),
            },
            {
                "reservation_id": "or-20d",
                "scope_key": DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
                "actual_usd": "0.004",
                "state": "COMMITTED",
                "created_at": t_20d.timestamp(),
                "committed_at": t_20d.timestamp(),
            },
        ],
    )

    assert set(VALID_SINCE_WINDOWS) == {"24h", "7d", "all"}

    tel_24h = collect_cascade_telemetry(tmp_path, since="24h", now=_REF_NOW)
    assert tel_24h["tiers"]["s0_blood"]["calls"] == 1
    assert tel_24h["tiers"]["s2a_openrouter"]["ledger_committed_calls"] == 1
    assert tel_24h["tiers"]["s2a_openrouter"]["realized_spend_usd"] == pytest.approx(0.001)

    tel_7d = collect_cascade_telemetry(tmp_path, since="7d", now=_REF_NOW)
    assert tel_7d["tiers"]["s0_blood"]["calls"] == 2
    assert tel_7d["tiers"]["s2a_openrouter"]["ledger_committed_calls"] == 2
    assert tel_7d["tiers"]["s2a_openrouter"]["realized_spend_usd"] == pytest.approx(0.003)

    tel_all = collect_cascade_telemetry(tmp_path, since="all", now=_REF_NOW)
    assert tel_all["tiers"]["s0_blood"]["calls"] == 3
    assert tel_all["tiers"]["s2a_openrouter"]["ledger_committed_calls"] == 3
    assert tel_all["tiers"]["s2a_openrouter"]["realized_spend_usd"] == pytest.approx(0.007)

    with pytest.raises(ValueError):
        collect_cascade_telemetry(tmp_path, since="30d", now=_REF_NOW)


def test_roi_delta_math_and_formatter() -> None:
    synthetic_telemetry = {
        "schema_version": CASCADE_SCHEMA_VERSION,
        "since": "all",
        "observed": True,
        "tiers": {
            "s0_blood": {
                "observed": True,
                "calls": 10,
                "degraded_calls": 1,
                "smartscript_calls": 2,
                "realized_spend_usd": 0.0,
                "cache_savings_usd": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "cost_metered": True,
                "cost_status": "local_zero_cost",
                "latency_ms": {"count": 10, "total": 100.0, "avg": 10.0, "p50": 10.0, "p95": 20.0},
            },
            "s1_jev": {
                "observed": True,
                "calls": 5,
                "model": HOSTED_JEV_MODEL_ID,
                "endpoint": HOSTED_JEV_ENDPOINT,
                "realized_spend_usd": 0.001,
                "cache_savings_usd": 0.0005,
                "input_tokens": 5000,
                "output_tokens": 0,
                "cached_tokens": 2000,
                "cache_hits": 2,
                "cache_hit_rate": 0.4,
                "cost_metered": True,
                "cost_status": "metered_hosted_api",
                "latency_ms": {"count": 5, "total": 500.0, "avg": 100.0, "p50": 95.0, "p95": 150.0},
                "budget_ledger": {"observed": True, "committed_count": 5, "actual_usd": 0.001},
            },
            "s2a_openrouter": {
                "observed": True,
                "calls": 2,
                "model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
                "spend_source": "jsonl_receipts",
                "realized_spend_usd": 0.004,
                "cache_savings_usd": 0.001,
                "input_tokens": 1000,
                "output_tokens": 500,
                "cached_tokens": 200,
                "cost_metered": True,
                "cost_status": "metered_hosted_api",
                "latency_ms": {"count": 2, "total": 800.0, "avg": 400.0, "p50": 400.0, "p95": 450.0},
            },
            "s2b_swarm": {
                "observed": True,
                "calls": 3,
                "bus_committed": 2,
                "bus_expired": 1,
                "bus_rolled_back": 0,
                "realized_spend_usd": 0.0,
                "cache_savings_usd": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "cost_metered": False,
                "cost_status": "unmetered_counts_only",
                "latency_ms": {"count": 0, "total": 0.0, "avg": 0.0, "p50": 0.0, "p95": 0.0},
            },
        },
        "reconciliation": {
            "budget_ledger_observed": True,
            "budget_ledger_error": None,
            "dogfood_run_mirrors_daily_jev": True,
            "jev_receipts_vs_daily_jev_usd_delta": 0.0,
            "jev_receipts_vs_daily_jev_call_delta": 0,
            "double_counting_prevented": ["dogfood_run mirrors daily_jev"],
        },
    }

    roi = compute_cascade_roi(synthetic_telemetry)
    assert roi["schema_version"] == ROI_SCHEMA_VERSION
    assert roi["observed"] is True
    assert roi["measured"]["total_calls"] == 20
    assert roi["measured"]["realized_spend_usd"] == pytest.approx(0.005)
    assert roi["measured"]["cache_savings_usd"] == pytest.approx(0.0015)
    assert roi["measured"]["unmetered_tiers"] == ["s2b_swarm"]

    expected_baseline_usd = (
        10 * DEFAULT_COUNTERFACTUAL_ASSUMPTIONS["s0_blood"]["baseline_usd_per_call"]
        + 5 * DEFAULT_COUNTERFACTUAL_ASSUMPTIONS["s1_jev"]["baseline_usd_per_call"]
        + 2 * DEFAULT_COUNTERFACTUAL_ASSUMPTIONS["s2a_openrouter"]["baseline_usd_per_call"]
    )
    expected_baseline_tokens = (
        10 * DEFAULT_COUNTERFACTUAL_ASSUMPTIONS["s0_blood"]["baseline_tokens_per_call"]
        + 5 * DEFAULT_COUNTERFACTUAL_ASSUMPTIONS["s1_jev"]["baseline_tokens_per_call"]
        + 2 * DEFAULT_COUNTERFACTUAL_ASSUMPTIONS["s2a_openrouter"]["baseline_tokens_per_call"]
    )
    expected_baseline_latency = (
        10 * DEFAULT_COUNTERFACTUAL_ASSUMPTIONS["s0_blood"]["baseline_latency_ms_per_call"]
        + 5 * DEFAULT_COUNTERFACTUAL_ASSUMPTIONS["s1_jev"]["baseline_latency_ms_per_call"]
        + 2 * DEFAULT_COUNTERFACTUAL_ASSUMPTIONS["s2a_openrouter"]["baseline_latency_ms_per_call"]
    )
    cb = roi["counterfactual_baseline"]
    assert cb["provenance"] == "derived_counterfactual"
    assert cb["assumptions"] == DEFAULT_COUNTERFACTUAL_ASSUMPTIONS
    assert cb["baseline_usd"] == pytest.approx(expected_baseline_usd)
    assert cb["baseline_tokens_est"] == pytest.approx(expected_baseline_tokens)
    assert cb["baseline_latency_ms_est"] == pytest.approx(expected_baseline_latency)

    delta = roi["delta"]
    assert delta["provenance"] == "derived_counterfactual"
    assert delta["usd_saved"] == pytest.approx(expected_baseline_usd - 0.005)
    assert delta["savings_pct"] == pytest.approx(
        ((expected_baseline_usd - 0.005) / expected_baseline_usd) * 100.0, rel=1e-3
    )
    assert delta["tokens_saved_est"] == int(expected_baseline_tokens) - 6500
    assert delta["latency_ms_saved_est"] == pytest.approx(expected_baseline_latency - 1400.0)
    assert delta["cascade_cost_multiplier"] == pytest.approx(
        round(expected_baseline_usd / 0.005, 2)
    )

    rendered = format_cascade_cost_summary(
        {"cascade_telemetry": synthetic_telemetry, "roi": roi},
        base_summary="BASE SUMMARY",
    )
    assert "BASE SUMMARY" in rendered
    assert "4-System Adaptive Cascade" in rendered
    assert HOSTED_JEV_MODEL_ID in rendered
    assert "unmetered" in rendered.lower()
    assert "derived_counterfactual" in rendered.lower() or "counterfactual" in rendered.lower()


def test_cli_end_to_end_populated_repo(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ops = tmp_path / ".ops"
    now_iso = _iso(datetime.now(timezone.utc) - timedelta(minutes=10))
    _write_jsonl(
        ops / "capability_ledger.jsonl",
        [
            {
                "event_id": "cli-blood-1",
                "kind": "native_blood",
                "capability_id": "blood.scan",
                "stage": "effective",
                "latency_ms": 12.0,
                "ts_utc": now_iso,
            }
        ],
    )
    _write_jsonl(
        ops / "jev_receipts.jsonl",
        _chain_jev_receipts(
            [
                {
                    "schema_version": "jev_receipt.v1",
                    "call_id": "cli-jev-1",
                    "model": HOSTED_JEV_MODEL_ID,
                    "endpoint": HOSTED_JEV_ENDPOINT,
                    "execution_mode": "hosted_api",
                    "input_tokens": 1000,
                    "output_tokens": 0,
                    "cached_tokens": 0,
                    "cache_hit": False,
                    "realized_spend_usd": 0.000042,
                    "latency_ms": 90.0,
                    "ts_utc": now_iso,
                }
            ]
        ),
    )

    rc = cli_main(["cost", "--json", "--repo", str(tmp_path)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == COST_ARBITRAGE_SCHEMA_VERSION
    assert payload["observed"] is True
    assert payload["jev_calls"] == 1
    assert payload["s0_blood_zero_cost_calls"] == 1
    assert payload["jev_chain"]["valid"] is True
    assert payload["cascade_telemetry"]["observed"] is True
    assert payload["cascade_telemetry"]["tiers"]["s0_blood"]["calls"] == 1
    assert payload["cascade_telemetry"]["tiers"]["s1_jev"]["calls"] == 1
    assert payload["roi"]["observed"] is True
    assert payload["roi"]["measured"]["total_calls"] == 2

    rc_text = cli_main(["cost", "--repo", str(tmp_path)])
    assert rc_text == 0
    text = capsys.readouterr().out
    assert "4-System Adaptive Cascade" in text
    assert HOSTED_JEV_MODEL_ID in text
