"""Real-behavior tests for P38-4 4-axis live compounding telemetry export."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    OPENROUTER_ENDPOINT,
)
from fractalpus.vitals import reporting, scoreboard_publisher
from fractalpus.vitals.scoreboard_publisher import (
    COMPOUNDING_PROOF_SCHEMA_VERSION,
    UNMEASURED,
    build_compounding_proof_payload,
    collect_scoreboard_metrics,
    export_compounding_proof_dashboard,
    redact_public_payload,
    redact_public_text,
    render_compounding_proof_markdown,
)


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(json.dumps(row) for row in rows) + "\n"
    path.write_text(content, encoding="utf-8")


def _create_budget_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE reservations (
                id TEXT PRIMARY KEY,
                state TEXT,
                estimated_usd TEXT,
                actual_usd TEXT,
                refund_usd TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE window_spend (
                scope TEXT,
                spent_usd TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE scope_caps (
                scope TEXT PRIMARY KEY,
                cap_usd TEXT
            )
            """
        )
        conn.executemany(
            "INSERT INTO reservations VALUES (?, ?, ?, ?, ?)",
            [
                ("res-1", "COMMITTED", "0.025000", "0.018000", "0.007000"),
                ("res-2", "COMMITTED", "0.015000", "0.012000", "0.003000"),
            ],
        )
        conn.execute("INSERT INTO window_spend VALUES (?, ?)", ("daily_embedded_llm", "0.030000"))
        conn.commit()
    finally:
        conn.close()


def _populate_full_live_ops(ops_dir: Path) -> None:
    ops_dir.mkdir(parents=True, exist_ok=True)

    _write_jsonl(
        ops_dir / "capability_ledger.jsonl",
        [
            {
                "capability_id": "vitals.reporting",
                "state": "invoked",
                "provenance": {"source": "live_execution"},
                "timestamp_utc": "2026-12-30T18:00:00Z",
            },
            {
                "capability_id": "vitals.reporting",
                "state": "effective",
                "provenance": {"source": "live_execution"},
                "timestamp_utc": "2026-12-30T18:01:00Z",
            },
            {
                "capability_id": "smartscripts.runner",
                "state": "invoked",
                "provenance": {"source": "live_execution"},
                "timestamp_utc": "2026-12-30T18:02:00Z",
            },
        ],
    )

    _create_budget_db(ops_dir / "budget_ledger.db")

    _write_jsonl(
        ops_dir / "jev_receipts.jsonl",
        [
            {
                "call_id": "jev-call-1",
                "answered_model": HOSTED_JEV_MODEL_ID,
                "caller_scope": "dogfood_run",
                "cost_usd_est": "0.001200",
                "cache_hit": False,
                "timestamp_utc": "2026-12-30T18:03:00Z",
            },
            {
                "call_id": "jev-call-2",
                "answered_model": HOSTED_JEV_MODEL_ID,
                "caller_scope": "dogfood_run",
                "cost_usd_est": "0.000800",
                "cache_hit": True,
                "timestamp_utc": "2026-12-30T18:04:00Z",
            },
        ],
    )

    _write_jsonl(
        ops_dir / "wave_scorecard.jsonl",
        [
            {
                "wave_id": "wave-p38-4",
                "timestamp_utc": "2026-12-30T18:05:00Z",
                "perturbation_pass_rate": 0.96,
                "hook_latency_ms_p50": 14.5,
                "prevented_disaster_credits": 3,
                "generational_e_value": 2.4,
                "verified_pr_merges": 5,
            }
        ],
    )

    _write_jsonl(
        ops_dir / "smartscripts" / "exec_receipts.jsonl",
        [
            {
                "script": "lint_check",
                "ok": True,
                "latency_ms": 11.0,
                "cost_usd": "0.000000",
                "timestamp_utc": "2026-12-30T18:06:00Z",
            },
            {
                "script": "type_check",
                "exit_code": 0,
                "latency_ms": 19.0,
                "cost_usd": "0.000000",
                "timestamp_utc": "2026-12-30T18:07:00Z",
            },
        ],
    )

    _write_jsonl(
        ops_dir / "blood_s0_receipts.jsonl",
        [
            {
                "hook": "pre_tool_use",
                "status": "ok",
                "latency_ms": 2.5,
                "cost_usd": "0.000000",
                "timestamp_utc": "2026-12-30T18:08:00Z",
            },
            {
                "hook": "post_tool_use",
                "status": "success",
                "latency_ms": 4.5,
                "cost_usd": "0.000000",
                "timestamp_utc": "2026-12-30T18:09:00Z",
            },
        ],
    )

    _write_jsonl(
        ops_dir / "openrouter_receipts.jsonl",
        [
            {
                "answered_model": f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor",
                "route": "floor",
                "latency_ms": 420.0,
                "cost_usd": "0.004500",
                "timestamp_utc": "2026-12-30T18:10:00Z",
            },
            {
                "answered_model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
                "provider_sort": "price",
                "latency_ms": 380.0,
                "cost_usd": "0.003500",
                "timestamp_utc": "2026-12-30T18:11:00Z",
            },
        ],
    )


def test_four_axis_compounding_proof_across_all_real_ledgers(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _populate_full_live_ops(ops_dir)

    payload = build_compounding_proof_payload(ops_dir, head_sha="abc1234")

    assert payload["schema_version"] == COMPOUNDING_PROOF_SCHEMA_VERSION
    assert payload["head_sha"] == "abc1234"
    assert payload["provenance"] == "live_verified"
    assert payload["measured_axes_count"] == 4
    assert payload["total_axes_count"] == 4
    assert payload["unmeasured_axes"] == []

    axes = payload["axes"]
    assert axes["freshness"]["status"] == "MEASURED"
    assert axes["freshness"]["provenance"] == "live_verified"
    assert axes["freshness"]["latest_timestamp_utc"] == "2026-12-30T18:11:00Z"
    assert axes["freshness"]["measured_sources_count"] >= 7

    assert axes["accuracy"]["status"] == "MEASURED"
    assert axes["accuracy"]["provenance"] == "live_verified"
    assert axes["accuracy"]["perturbation_pass_rate"] == 0.96
    assert axes["accuracy"]["effective_ratio"] == 0.5
    assert axes["accuracy"]["prevented_disaster_credits"] == 3
    assert axes["accuracy"]["generational_e_value"] == 2.4
    assert axes["accuracy"]["verified_pr_merges"] == 5

    assert axes["cost"]["status"] == "MEASURED"
    assert axes["cost"]["provenance"] == "live_verified"
    assert axes["cost"]["jev_cost_usd_est_total"] == "0.002000"
    assert axes["cost"]["budget_actual_usd_total"] == "0.030000"
    assert axes["cost"]["budget_estimated_usd_total"] == "0.040000"
    assert axes["cost"]["openrouter_cost_usd_total"] == "0.008000"
    assert axes["cost"]["smartscripts_cost_usd_total"] == "0.000000"
    assert axes["cost"]["blood_s0_cost_usd_total"] == "0.000000"

    assert axes["speed"]["status"] == "MEASURED"
    assert axes["speed"]["provenance"] == "live_verified"
    assert axes["speed"]["hook_latency_ms_p50"] == 14.5
    assert axes["speed"]["blood_s0_latency_ms_p50"] == 3.5
    assert axes["speed"]["smartscripts_latency_ms_p50"] == 15.0
    assert axes["speed"]["openrouter_latency_ms_p50"] == 400.0

    tiers = payload["tiers"]
    assert tiers["blood_s0"]["total_executions"] == 2
    assert tiers["blood_s0"]["success_count"] == 2
    assert tiers["smartscripts"]["total_executions"] == 2
    assert tiers["smartscripts"]["success_count"] == 2
    assert tiers["hosted_jev"]["total_calls"] == 2
    assert tiers["hosted_jev"]["cache_hits"] == 1
    assert tiers["openrouter_floor"]["total_calls"] == 2
    assert tiers["openrouter_floor"]["floor_routed_calls"] == 2
    assert tiers["openrouter_floor"]["budget_reservation_count"] == 2


def test_honest_provenance_missing_and_empty_ops(tmp_path: Path) -> None:
    missing_ops = tmp_path / "does_not_exist"
    payload = build_compounding_proof_payload(missing_ops)

    assert payload["provenance"] == UNMEASURED
    assert payload["measured_axes_count"] == 0
    assert payload["total_axes_count"] == 4
    assert payload["unmeasured_axes"] == ["accuracy", "cost", "freshness", "speed"]

    for axis_name in ("freshness", "accuracy", "cost", "speed"):
        axis = payload["axes"][axis_name]
        assert axis["status"] == UNMEASURED
        assert axis["provenance"] == UNMEASURED

    assert payload["axes"]["freshness"]["latest_timestamp_utc"] is None
    assert payload["axes"]["accuracy"]["perturbation_pass_rate"] is None
    assert payload["axes"]["cost"]["jev_cost_usd_est_total"] is None
    assert payload["axes"]["speed"]["hook_latency_ms_p50"] is None

    empty_ops = tmp_path / "empty_ops"
    empty_ops.mkdir()
    empty_payload = build_compounding_proof_payload(empty_ops)
    assert empty_payload["provenance"] == UNMEASURED
    assert empty_payload["measured_axes_count"] == 0


def test_honest_provenance_synthetic_and_dry_run_marked_unit_verified(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / "smartscripts" / "exec_receipts.jsonl",
        [
            {
                "script": "smoke",
                "ok": True,
                "dry_run": True,
                "latency_ms": 8.0,
                "cost_usd": "0.000000",
                "timestamp_utc": "2026-12-30T18:20:00Z",
            }
        ],
    )
    _write_jsonl(
        ops_dir / "blood_s0_receipts.jsonl",
        [
            {
                "hook": "session_start",
                "ok": True,
                "fixture": True,
                "latency_ms": 3.0,
                "cost_usd": "0.000000",
                "timestamp_utc": "2026-12-30T18:21:00Z",
            }
        ],
    )
    _write_jsonl(
        ops_dir / "openrouter_receipts.jsonl",
        [
            {
                "answered_model": f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor",
                "provenance": "synthetic_test",
                "latency_ms": 250.0,
                "cost_usd": "0.001000",
                "timestamp_utc": "2026-12-30T18:22:00Z",
            }
        ],
    )

    payload = build_compounding_proof_payload(ops_dir)
    assert payload["provenance"] == "unit_verified"
    assert payload["provenance"] != "live_verified"
    assert payload["axes"]["freshness"]["provenance"] == "unit_verified"
    assert payload["axes"]["cost"]["provenance"] == "unit_verified"
    assert payload["axes"]["speed"]["provenance"] == "unit_verified"
    assert payload["axes"]["accuracy"]["status"] == UNMEASURED


def test_zero_cap_policy_and_canonical_ledger_constants(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    payload = build_compounding_proof_payload(ops_dir)
    policy = payload["zero_cap_policy"]

    assert policy["openrouter_floor_uncapped"] is True
    assert policy["daily_budget_usd"] is None
    assert policy["endpoint"] == OPENROUTER_ENDPOINT
    assert policy["default_model"] == OPENROUTER_DEEPSEEK_V41_1214_MODEL
    assert policy["hosted_jev_model"] == HOSTED_JEV_MODEL_ID
    assert policy["hosted_jev_endpoint"] == HOSTED_JEV_ENDPOINT

    assert payload["tiers"]["hosted_jev"]["model"] == HOSTED_JEV_MODEL_ID
    assert payload["tiers"]["hosted_jev"]["endpoint"] == HOSTED_JEV_ENDPOINT
    assert payload["tiers"]["openrouter_floor"]["endpoint"] == OPENROUTER_ENDPOINT
    assert payload["tiers"]["openrouter_floor"]["default_model"] == OPENROUTER_DEEPSEEK_V41_1214_MODEL


def test_public_private_airlock_redaction_json_and_markdown(tmp_path: Path) -> None:
    fake_api_key = "sk" + "-" + "live9876543210abcdef"
    fake_or_key = "or" + "-" + "v1_9876543210abcdef"
    fake_bearer = "Bearer " + "eyJhbGciOiJIUzI1NiJ9.payload.sig"
    win_path = "C:" + "\\Users\\" + "alice\\work\\secret_project\\.ops\\receipts.jsonl"
    linux_path = "/ho" + "me/" + "bob/private/ops/ledger.jsonl"
    mac_path = "/Use" + "rs/" + "carol/Documents/keys.txt"

    raw_text = (
        f"key={fake_api_key} other={fake_or_key} auth={fake_bearer} "
        f"win={win_path} linux={linux_path} mac={mac_path}"
    )
    redacted_text = redact_public_text(raw_text)
    for sensitive in (fake_api_key, fake_or_key, "eyJhbGciOiJIUzI1NiJ9", "alice", "bob", "carol"):
        assert sensitive not in redacted_text
    assert redacted_text.count("[REDACTED_SECRET]") >= 3
    assert redacted_text.count("[REDACTED_PATH]") >= 3

    nested = redact_public_payload(
        {
            "note": f"token={fake_api_key}",
            "paths": [win_path, linux_path, mac_path],
            "auth": fake_bearer,
        }
    )
    serialized = json.dumps(nested)
    for sensitive in (fake_api_key, "eyJhbGciOiJIUzI1NiJ9", "alice", "bob", "carol"):
        assert sensitive not in serialized
    assert "[REDACTED_SECRET]" in serialized
    assert "[REDACTED_PATH]" in serialized

    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / "openrouter_receipts.jsonl",
        [
            {
                "answered_model": f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor",
                "route": "floor",
                "cost_usd": "0.002500",
                "latency_ms": 300.0,
                "timestamp_utc": "2026-12-30T18:30:00Z",
            }
        ],
    )
    out_json = tmp_path / "exports" / "compounding_proof.json"
    out_md = tmp_path / "exports" / "compounding_proof.md"
    export_compounding_proof_dashboard(
        ops_dir,
        out_json=out_json,
        out_md=out_md,
        head_sha=f"sha-{fake_api_key} {win_path}",
        redact=True,
    )

    json_text = out_json.read_text(encoding="utf-8")
    md_text = out_md.read_text(encoding="utf-8")
    for text in (json_text, md_text):
        assert fake_api_key not in text
        assert "alice" not in text
        assert "[REDACTED_SECRET]" in text
        assert "[REDACTED_PATH]" in text


def test_export_dashboard_and_cli_main_entrypoint(tmp_path: Path, capsys) -> None:
    ops_dir = tmp_path / ".ops"
    _populate_full_live_ops(ops_dir)

    out_json = tmp_path / "out" / "proof.json"
    out_md = tmp_path / "out" / "proof.md"
    res = export_compounding_proof_dashboard(
        ops_dir,
        out_json=out_json,
        out_md=out_md,
        head_sha="deadbeef",
    )
    assert res["status"] == "ok"
    assert out_json.is_file()
    assert out_md.is_file()
    assert res["json_bytes"] > 0
    assert res["markdown_bytes"] > 0

    parsed_file = json.loads(out_json.read_text(encoding="utf-8"))
    assert parsed_file["provenance"] == "live_verified"
    assert parsed_file["measured_axes_count"] == 4
    md_file = out_md.read_text(encoding="utf-8")
    assert "# Fractalpus 4-Axis Live Compounding Proof" in md_file
    assert "`live_verified`" in md_file

    # CLI JSON mode
    rc_json = scoreboard_publisher.main(
        ["--ops-dir", str(ops_dir), "--compounding-proof", "--json", "--head-sha", "cli123"]
    )
    assert rc_json == 0
    captured_json = capsys.readouterr().out
    cli_payload = json.loads(captured_json)
    assert cli_payload["head_sha"] == "cli123"
    assert cli_payload["provenance"] == "live_verified"
    assert cli_payload["measured_axes_count"] == 4

    # CLI Markdown mode
    rc_md = scoreboard_publisher.main(
        ["--ops-dir", str(ops_dir), "--compounding-proof", "--head-sha", "cli123"]
    )
    assert rc_md == 0
    captured_md = capsys.readouterr().out
    assert "# Fractalpus 4-Axis Live Compounding Proof" in captured_md
    assert "OpenRouter `:floor` Uncapped" in captured_md

    # Collect scoreboard metrics also embeds compounding_proof
    metrics = collect_scoreboard_metrics(ops_dir, head_sha="cli123")
    assert metrics["compounding_proof"]["provenance"] == "live_verified"
    rendered_md = render_compounding_proof_markdown(metrics["compounding_proof"])
    assert "4-Axis Matrix" in rendered_md


def test_vitals_reporting_formatters_with_and_without_compounding_proof(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    base_report = {
        "status": "ok",
        "health_state": "healthy",
        "alarms": [],
        "elapsed_ms": 12,
    }

    # Backward compatibility: WITHOUT compounding_proof or ops_dir
    assert reporting.format_vitals_banner(base_report) == ""
    md_plain = reporting.format_vitals_markdown(base_report)
    assert "### 4-Axis Compounding Proof" not in md_plain
    table_plain = reporting.format_vitals_table(base_report)
    assert "Compounding Proof:" not in table_plain
    oneline_plain = reporting.format_vitals_oneline(base_report)
    assert "compounding=" not in oneline_plain
    json_plain = reporting.format_vitals_json_summary(base_report)
    assert "compounding_proof" not in json_plain

    # WITH ops_dir (live ledgers)
    ops_dir = tmp_path / ".ops"
    _populate_full_live_ops(ops_dir)

    banner_live = reporting.format_vitals_banner(base_report, ops_dir=ops_dir)
    assert "[COMPOUNDING PROOF]" in banner_live
    assert "provenance=live_verified" in banner_live
    assert "measured=4/4" in banner_live

    md_live = reporting.format_vitals_markdown(base_report, ops_dir=ops_dir)
    assert "### 4-Axis Compounding Proof" in md_live
    assert "`live_verified`" in md_live
    assert "`uncapped`" in md_live

    table_live = reporting.format_vitals_table(base_report, ops_dir=ops_dir)
    assert "Compounding Proof: provenance=live_verified" in table_live
    assert "axes=4/4" in table_live

    oneline_live = reporting.format_vitals_oneline(base_report, ops_dir=ops_dir)
    assert "compounding=live_verified:4/4" in oneline_live

    json_live = reporting.format_vitals_json_summary(base_report, ops_dir=ops_dir)
    assert "compounding_proof" in json_live
    assert json_live["compounding_proof"]["provenance"] == "live_verified"
    assert json_live["compounding_proof"]["measured_axes_count"] == 4
    assert json_live["compounding_proof"]["uncapped"] is True

    # WITH embedded compounding_proof dict directly on report
    proof_payload = build_compounding_proof_payload(ops_dir)
    report_with_proof = {**base_report, "compounding_proof": proof_payload}
    json_embedded = reporting.format_vitals_json_summary(report_with_proof)
    assert json_embedded["compounding_proof"]["provenance"] == "live_verified"
    assert json_embedded["compounding_proof"]["measured_axes_count"] == 4
