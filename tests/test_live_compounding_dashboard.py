"""End-to-end tests for fractalpus.economics.live_compounding_dashboard and CLI."""

from __future__ import annotations

import argparse
import ast
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import compounding_dashboard_cmd
from fractalpus.economics import live_compounding_dashboard as lcd


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n",
        encoding="utf-8",
    )


def _write_budget_sqlite(db_path: Path, rows: list[dict[str, Any]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jev_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                shift_id TEXT,
                model TEXT,
                tier TEXT,
                cost_usd REAL,
                baseline_cost_usd REAL,
                tokens INTEGER,
                latency_ms REAL,
                tasks INTEGER,
                prs INTEGER,
                provenance TEXT
            )
            """
        )
        for r in rows:
            conn.execute(
                """
                INSERT INTO jev_ledger (
                    timestamp, shift_id, model, tier, cost_usd, baseline_cost_usd,
                    tokens, latency_ms, tasks, prs, provenance
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r.get("timestamp", "2026-12-30T10:00:00Z"),
                    r.get("shift_id", "shift-1"),
                    r.get("model", "jev-1.16.0"),
                    r.get("tier", "S1"),
                    r.get("cost_usd", 0.02),
                    r.get("baseline_cost_usd", 0.10),
                    r.get("tokens", 1200),
                    r.get("latency_ms", 250.0),
                    r.get("tasks", 1),
                    r.get("prs", 0),
                    r.get("provenance", "unit_verified"),
                ),
            )
        conn.commit()


def _populate_repo_fixtures(repo: Path, idx: int, *, provenance: str = "unit_verified") -> None:
    ts = f"2026-12-30T10:{idx % 60:02d}:00Z"
    shift_id = "shift-1" if idx % 2 == 0 else "shift-2"
    _write_jsonl(
        repo / ".ops" / "blood_benchmarks.jsonl",
        [
            {
                "timestamp": ts,
                "shift_id": shift_id,
                "tier": "S0",
                "model": "blood-s0",
                "cost_usd": 0.0,
                "baseline_cost_usd": 0.05,
                "latency_ms": 12.5,
                "tasks": 1,
                "prs": 0,
                "provenance": provenance,
            }
        ],
    )
    _write_jsonl(
        repo / ".ops" / "jev_receipts.jsonl",
        [
            {
                "timestamp": ts,
                "shift_id": shift_id,
                "tier": "S1",
                "model": "jev-1.16.0",
                "cost_usd": 0.04,
                "baseline_cost_usd": 0.20,
                "latency_ms": 180.0,
                "tasks": 1,
                "prs": 1 if idx % 3 == 0 else 0,
                "provenance": provenance,
            }
        ],
    )
    _write_budget_sqlite(
        repo / ".ops" / "budget_ledger.sqlite",
        [
            {
                "timestamp": ts,
                "shift_id": shift_id,
                "tier": "S1",
                "model": "jev-1.16.0",
                "cost_usd": 0.03,
                "baseline_cost_usd": 0.15,
                "tokens": 900,
                "latency_ms": 150.0,
                "tasks": 1,
                "prs": 0,
                "provenance": provenance,
            }
        ],
    )
    _write_jsonl(
        repo / ".ops" / "s2_arbitrage_cache.jsonl",
        [
            {
                "timestamp": ts,
                "shift_id": shift_id,
                "tier": "S2",
                "model": "deepseek/deepseek-v4.1-1214:floor",
                "cost_usd": 0.05,
                "baseline_cost_usd": 0.25,
                "latency_ms": 420.0,
                "tasks": 1,
                "prs": 1,
                "provenance": provenance,
            }
        ],
    )
    _write_jsonl(
        repo / ".ops" / "smartscripts" / "exec_receipts.jsonl",
        [
            {
                "timestamp": ts,
                "shift_id": shift_id,
                "tier": "smartscript",
                "model": "smartscript",
                "cost_usd": 0.0,
                "baseline_cost_usd": 0.10,
                "latency_ms": 5.0,
                "tasks": 1,
                "prs": 0,
                "zero_dollar_hit": True,
                "provenance": provenance,
            }
        ],
    )


def test_wheel_safe_no_scripts_imports() -> None:
    for mod_path in (Path(lcd.__file__), Path(compounding_dashboard_cmd.__file__)):
        tree = ast.parse(mod_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("scripts"), (
                        f"Forbidden scripts import {alias.name} in {mod_path}"
                    )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith("scripts"), (
                    f"Forbidden from-scripts import {module} in {mod_path}"
                )


def test_resolve_tier_models_returns_non_empty_strings(tmp_path: Path) -> None:
    models = lcd.resolve_tier_models(tmp_path)
    assert isinstance(models, dict)
    assert models
    for key, val in models.items():
        assert isinstance(key, str) and key
        assert isinstance(val, str) and val


def test_multi_repo_aggregation_no_static_cap(tmp_path: Path) -> None:
    repo_count = 14
    repos: list[Path] = []
    for i in range(repo_count):
        repo = tmp_path / f"repo_{i:02d}"
        _populate_repo_fixtures(repo, i, provenance="unit_verified")
        repos.append(repo)

    snapshot = lcd.build_dashboard_snapshot(repos, shift_hours=8.0)
    data = lcd.snapshot_to_dict(snapshot)

    assert len(data["repo_labels"]) == repo_count
    # Each repo has 5 records across the 4 sources (blood, jev jsonl, jev sqlite, s2, smartscript)
    assert data["total_receipts"] >= repo_count * 4
    # Must be cleanly JSON serializable
    encoded = json.dumps(data)
    assert json.loads(encoded)["total_receipts"] == data["total_receipts"]


def test_shift_over_shift_compounding_delta_math(tmp_path: Path) -> None:
    repo = tmp_path / "math_repo"
    # Shift 1: 4 tasks, 2 PRs, cost 0.80, baseline 1.60 -> 0.25 PR/hr, $0.20/task, $0.80 savings (50%)
    # Shift 2: 8 tasks, 6 PRs, cost 0.80, baseline 2.40 -> 0.75 PR/hr, $0.10/task, $1.60 savings (66.67%)
    _write_jsonl(
        repo / ".ops" / "blood_benchmarks.jsonl",
        [
            {
                "timestamp": "2026-12-30T00:00:00Z",
                "shift_id": "shift-1",
                "tier": "S0",
                "cost_usd": 0.0,
                "baseline_cost_usd": 0.20,
                "latency_ms": 10.0,
                "tasks": 1,
                "prs": 0,
                "provenance": "unit_verified",
            },
            {
                "timestamp": "2026-12-30T08:00:00Z",
                "shift_id": "shift-2",
                "tier": "S0",
                "cost_usd": 0.0,
                "baseline_cost_usd": 0.40,
                "latency_ms": 10.0,
                "tasks": 2,
                "prs": 1,
                "provenance": "unit_verified",
            },
        ],
    )
    _write_jsonl(
        repo / ".ops" / "jev_receipts.jsonl",
        [
            {
                "timestamp": "2026-12-30T01:00:00Z",
                "shift_id": "shift-1",
                "tier": "S1",
                "cost_usd": 0.30,
                "baseline_cost_usd": 0.60,
                "latency_ms": 100.0,
                "tasks": 1,
                "prs": 1,
                "provenance": "unit_verified",
            },
            {
                "timestamp": "2026-12-30T09:00:00Z",
                "shift_id": "shift-2",
                "tier": "S1",
                "cost_usd": 0.30,
                "baseline_cost_usd": 0.80,
                "latency_ms": 100.0,
                "tasks": 2,
                "prs": 2,
                "provenance": "unit_verified",
            },
        ],
    )
    _write_jsonl(
        repo / ".ops" / "s2_arbitrage_cache.jsonl",
        [
            {
                "timestamp": "2026-12-30T02:00:00Z",
                "shift_id": "shift-1",
                "tier": "S2",
                "cost_usd": 0.50,
                "baseline_cost_usd": 0.60,
                "latency_ms": 300.0,
                "tasks": 1,
                "prs": 1,
                "provenance": "unit_verified",
            },
            {
                "timestamp": "2026-12-30T10:00:00Z",
                "shift_id": "shift-2",
                "tier": "S2",
                "cost_usd": 0.50,
                "baseline_cost_usd": 0.80,
                "latency_ms": 300.0,
                "tasks": 2,
                "prs": 2,
                "provenance": "unit_verified",
            },
        ],
    )
    _write_jsonl(
        repo / ".ops" / "smartscripts" / "exec_receipts.jsonl",
        [
            {
                "timestamp": "2026-12-30T03:00:00Z",
                "shift_id": "shift-1",
                "tier": "smartscript",
                "cost_usd": 0.0,
                "baseline_cost_usd": 0.20,
                "latency_ms": 5.0,
                "tasks": 1,
                "prs": 0,
                "zero_dollar_hit": True,
                "provenance": "unit_verified",
            },
            {
                "timestamp": "2026-12-30T11:00:00Z",
                "shift_id": "shift-2",
                "tier": "smartscript",
                "cost_usd": 0.0,
                "baseline_cost_usd": 0.40,
                "latency_ms": 5.0,
                "tasks": 2,
                "prs": 1,
                "zero_dollar_hit": True,
                "provenance": "unit_verified",
            },
        ],
    )

    snapshot = lcd.build_dashboard_snapshot([repo], shift_hours=8.0)
    data = lcd.snapshot_to_dict(snapshot)
    shifts = data["shifts"]
    assert len(shifts) == 2

    s1, s2 = shifts[0], shifts[1]
    assert s1["pr_throughput_per_hour"] == pytest.approx(2 / 8.0, rel=1e-4)
    assert s2["pr_throughput_per_hour"] == pytest.approx(6 / 8.0, rel=1e-4)
    assert s1["usd_per_task"] == pytest.approx(0.80 / 4, rel=1e-4)
    assert s2["usd_per_task"] == pytest.approx(0.80 / 8, rel=1e-4)
    assert s1["arbitrage_savings_usd"] == pytest.approx(0.80, rel=1e-4)
    assert s2["arbitrage_savings_usd"] == pytest.approx(1.60, rel=1e-4)
    assert s1["arbitrage_savings_pct"] == pytest.approx(50.0, rel=1e-2)
    assert s2["arbitrage_savings_pct"] == pytest.approx(66.6667, rel=1e-2)

    for s in (s1, s2):
        tm = s["tier_mix"]
        total_share = tm["s0_share"] + tm["s1_share"] + tm["s2_share"] + tm["smartscript_share"]
        assert total_share == pytest.approx(1.0, rel=1e-4)
        assert s["smartscript_zero_dollar_hit_ratio"] > 0.0

    delta = data["latest_delta"]
    assert delta is not None
    assert delta["pr_throughput_delta_per_hour"] == pytest.approx(0.50, rel=1e-4)
    assert delta["usd_per_task_delta"] == pytest.approx(-0.10, rel=1e-4)


def test_honest_provenance_tagging(tmp_path: Path) -> None:
    assert lcd.classify_provenance({"provenance": "unit_verified"}) == "unit_verified"
    assert lcd.classify_provenance({"dry_run": True, "execution_mode": "live"}) == "unit_verified"
    assert lcd.classify_provenance({"synthetic": True, "live_execution": True}) == "unit_verified"
    assert lcd.classify_provenance({"mode": "mock", "provenance": "live_verified"}) == "unit_verified"

    assert lcd.classify_provenance({"provenance": "live_verified"}) == "live_verified"
    assert lcd.classify_provenance({"live_execution": True}) == "live_verified"
    assert lcd.classify_provenance({"execution_mode": "live"}) == "live_verified"
    assert lcd.classify_provenance({"mode": "live"}) == "live_verified"

    syn_repo = tmp_path / "syn_repo"
    _populate_repo_fixtures(syn_repo, 0, provenance="unit_verified")
    syn_snap = lcd.build_dashboard_snapshot([syn_repo])
    assert syn_snap.provenance == "unit_verified"

    live_repo = tmp_path / "live_repo"
    _populate_repo_fixtures(live_repo, 1, provenance="live_verified")
    live_snap = lcd.build_dashboard_snapshot([live_repo])
    assert live_snap.provenance == "live_verified"

    # Mixed shift MUST NOT falsely claim live_verified
    mixed_snap = lcd.build_dashboard_snapshot([syn_repo, live_repo])
    assert mixed_snap.provenance == "unit_verified"


def test_hard_privacy_rail_redacts_secrets_and_paths(tmp_path: Path) -> None:
    secrets = [
        "Bearer my-super-secret-bearer-token-999",
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123signature",
        "sk-" + "proj-1234567890abcdef1234567890",
        "or-v1-1234567890abcdef1234567890",
        "api_key=ultra_secret_key_value",
        "C:\\" + "Users\\" + "alice\\private\\repo",
        "/" + "home/" + "bob/private/repo",
        "/" + "Users/" + "carol/private/repo",
    ]
    raw = " | ".join(secrets)
    redacted = lcd.redact_text(raw)
    for needle in (
        "my-super-secret-bearer-token-999",
        "abc123signature",
        "sk-" + "proj-1234567890abcdef",
        "or-v1-1234567890abcdef",
        "ultra_secret_key_value",
        "alice",
        "bob",
        "carol",
    ):
        assert needle not in redacted, f"Leaked {needle!r} in redacted text: {redacted!r}"

    assert "alice" not in lcd.sanitize_repo_label("C:\\" + "Users\\" + "alice\\repo")
    assert "bob" not in lcd.sanitize_repo_label("/" + "home/" + "bob/repo")
    assert "carol" not in lcd.sanitize_repo_label("/" + "Users/" + "carol/repo")

    repo = tmp_path / "privacy_repo"
    _write_jsonl(
        repo / ".ops" / "jev_receipts.jsonl",
        [
            {
                "timestamp": "2026-12-30T10:00:00Z",
                "shift_id": "shift-1",
                "tier": "S1",
                "model": "jev-1.16.0",
                "cost_usd": 0.01,
                "baseline_cost_usd": 0.05,
                "tasks": 1,
                "notes": raw,
                "provenance": "unit_verified",
            }
        ],
    )
    snapshot = lcd.build_dashboard_snapshot([repo])
    as_json = json.dumps(lcd.snapshot_to_dict(snapshot))
    as_md = lcd.render_dashboard_markdown(snapshot)

    for output in (as_json, as_md):
        for needle in (
            "my-super-secret-bearer-token-999",
            "abc123signature",
            "sk-" + "proj-1234567890abcdef",
            "or-v1-1234567890abcdef",
            "ultra_secret_key_value",
            "alice",
            "bob",
            "carol",
        ):
            assert needle not in output, f"Leaked {needle!r} in dashboard output"


def test_cli_compounding_dashboard_subcommands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert compounding_dashboard_cmd.COMMAND_SPEC.name == "compounding-dashboard"
    assert compounding_dashboard_cmd.COMMAND_SPEC.group == "economics"

    repo1 = tmp_path / "cli_repo_1"
    repo2 = tmp_path / "cli_repo_2"
    _populate_repo_fixtures(repo1, 0)
    _populate_repo_fixtures(repo2, 1)

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    compounding_dashboard_cmd.register_parser(subparsers)

    # snapshot JSON
    args = parser.parse_args(
        ["compounding-dashboard", "snapshot", "--repos", str(repo1), str(repo2), "--format", "json"]
    )
    rc = compounding_dashboard_cmd.cmd_compounding_dashboard(args)
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert len(payload["repo_labels"]) == 2

    # deltas JSON
    args = parser.parse_args(
        ["compounding-dashboard", "deltas", "--repos", str(repo1), str(repo2), "--json"]
    )
    rc = compounding_dashboard_cmd.cmd_compounding_dashboard(args)
    assert rc == 0
    out = capsys.readouterr().out
    deltas_payload = json.loads(out)
    assert deltas_payload["repo_labels"] == ["cli_repo_1", "cli_repo_2"]
    assert str(repo1) not in out
    assert str(repo2) not in out
    assert lcd.sanitize_repo_label("C:\\" + "Users\\" + "alice") == "redacted-repo"
    assert lcd.sanitize_repo_label("/" + "Users/" + "carol") == "redacted-repo"
    assert lcd.sanitize_repo_label("/" + "home/" + "bob") == "redacted-repo"

    # export JSON
    json_out = tmp_path / "export.json"
    args = parser.parse_args(
        [
            "compounding-dashboard",
            "export",
            "--repos",
            str(repo1),
            str(repo2),
            "--format",
            "json",
            "--output",
            str(json_out),
        ]
    )
    rc = compounding_dashboard_cmd.cmd_compounding_dashboard(args)
    assert rc == 0
    assert json_out.exists()
    assert len(json.loads(json_out.read_text(encoding="utf-8"))["repo_labels"]) == 2

    # export Markdown
    md_out = tmp_path / "export.md"
    args = parser.parse_args(
        [
            "compounding-dashboard",
            "export",
            "--repos",
            str(repo1),
            str(repo2),
            "--format",
            "markdown",
            "--output",
            str(md_out),
        ]
    )
    rc = compounding_dashboard_cmd.cmd_compounding_dashboard(args)
    assert rc == 0
    assert md_out.exists()
    assert "#" in md_out.read_text(encoding="utf-8")
