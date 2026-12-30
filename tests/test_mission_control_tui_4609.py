"""Tests for #4609: Plain-English $0 Mission Control TUI & Status Dashboard v2."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.mission_control.data import (
    PLAIN_SUMMARY_SCHEMA_VERSION,
    SCHEMA_VERSION,
    collect_autopilot_health,
    collect_backlog_runway,
    collect_cost_savings_roi,
    collect_plain_english_summary,
    collect_release_train_status,
    collect_snapshot,
)
from fractalpus.mission_control.tui import (
    _sanitize_plain_english,
    render_plain_snapshot,
    run_snapshot,
)

REQUIRED_HEADINGS = (
    "Backlog Runway",
    "Active Waves",
    "Release Train",
    "Autopilot Health",
    "Cost & Savings ROI",
)

FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "36-char UUID",
        re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
    ),
    ("lane tag [L0-*..L3-*]", re.compile(r"\[L[0-3][^\]]*\]")),
    ("sniper_* or l[0-3]_* token", re.compile(r"\b(?:sniper|l[0-3])_[a-zA-Z0-9_-]+\b", re.IGNORECASE)),
    ("ticket soup #1234", re.compile(r"#\d+\b")),
    ("internal acronym", re.compile(r"\b(?:CID|PCP|BAI|MAST|S0|S1|S2)\b")),
    ("site-packages path", re.compile(r"site-packages", re.IGNORECASE)),
    ("plugin_root field", re.compile(r"\bplugin_root\b")),
    ("schema_version field", re.compile(r"\bschema_version\b")),
    ("legacy_org_config field", re.compile(r"\blegacy_org_config\b")),
    ("tick_latency_ms field", re.compile(r"\btick_latency_ms\b")),
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(json.dumps(row) for row in rows) + "\n"
    path.write_text(content, encoding="utf-8")


def _assert_all_sections_present(text: str) -> None:
    for heading in REQUIRED_HEADINGS:
        assert heading in text, f"Missing required heading {heading!r} in output:\n{text}"


def _assert_no_leaked_jargon(text: str) -> None:
    for label, pattern in FORBIDDEN_PATTERNS:
        match = pattern.search(text)
        assert match is None, (
            f"Leaked {label}: {match.group(0)!r} in output:\n{text}"
        )


def _populate_realistic_ops(repo_root: Path) -> Path:
    ops = repo_root / ".ops"
    ops.mkdir(parents=True, exist_ok=True)

    _write_json(
        ops / "board_audit_cache.json",
        {
            "total_findings": 7,
            "stale_in_progress": 2,
            "starved_mega_epics": 1,
            "generated_at": "2026-12-30T05:00:00Z",
        },
    )
    _write_json(
        ops / "mega_epics_cache.json",
        {"epics": [{"title": "Alpha"}, {"title": "Beta"}, {"title": "Gamma"}]},
    )
    _write_json(
        ops / "integration_backlog.json",
        {"items": [{"id": 1}, {"id": 2}, {"id": 3}, {"id": 4}]},
    )
    _write_json(
        ops / "release_train_subsystem_state.json",
        {
            "enabled": True,
            "status": "ready",
            "last_released_version": "2.4.0",
            "updated_utc": "2026-12-30T04:50:00Z",
        },
    )
    _write_json(
        ops / "live_release_activation_receipt.json",
        {
            "activated_version": "2.4.1",
            "activated_utc": "2026-12-30T04:55:00Z",
        },
    )
    _write_json(
        ops / "autopilot_daemon.json",
        {
            "status": "healthy",
            "duration_ms": 142.4,
            "tick_latency_ms": 138.0,
            "tick_count": 42,
            "last_tick_utc": "2026-12-30T05:01:00Z",
            "last_errors": [],
            "active_subsystems": ["backlog", "release_train"],
            "backpressure": {"can_spawn": True},
        },
    )
    _write_json(
        ops / "bus" / "directory.json",
        {
            "agents": [
                {
                    "conversation_id": "11111111-2222-3333-4444-555555555555",
                    "level": "L0",
                    "role": "l0_coordinator",
                    "title": "[L0-MAIN] CID PCP BAI MAST S0 S1 S2 #1894",
                    "status": "active",
                },
                {
                    "conversation_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                    "level": "L3",
                    "role": "sniper_test",
                    "title": "[L3-F3-1] sniper_test working on #1894",
                    "status": "running",
                },
                {
                    "conversation_id": "99999999-8888-7777-6666-555555555555",
                    "level": "L2",
                    "role": "l2_feature",
                    "title": "legacy_org_config plugin_root schema_version",
                    "status": "idle",
                },
            ]
        },
    )
    _write_jsonl(
        ops / "capability_ledger.jsonl",
        [
            {"state": "invoked", "kind": "native_blood", "cost_usd": 0.0},
            {"state": "completed", "kind": "native_blood", "cost_usd": 0.0},
            {"state": "completed", "kind": "smartscript", "cost_usd": 0.0},
            {"state": "completed", "kind": "local", "cost_usd": 0.0},
        ],
    )
    _write_jsonl(
        ops / "smartscripts" / "exec_receipts.jsonl",
        [
            {"script": "health_check", "cost_usd": 0.0},
            {"script": "lint_fast", "cost_usd": 0.0},
        ],
    )
    _write_jsonl(
        ops / "jev_receipts.jsonl",
        [
            {"cost_usd": 0.0125, "cache_savings_usd": 0.005},
            {"cost_usd_est": 0.0075, "cache_savings_usd": 0.0025},
        ],
    )
    _write_jsonl(
        ops / "openrouter" / "receipts.jsonl",
        [
            {"spend_usd": 0.05, "cache_savings_usd": 0.02},
        ],
    )
    return ops


def test_collectors_with_realistic_ops(tmp_path: Path) -> None:
    _populate_realistic_ops(tmp_path)

    runway = collect_backlog_runway(tmp_path)
    assert runway["observed"] is True
    assert runway["status"] == "needs_attention"
    assert runway["total_items"] == 7
    assert runway["stale_in_progress"] == 2
    assert runway["starved_epics"] == 1
    assert runway["mega_epics_tracked"] == 3
    assert runway["updated_utc"] == "2026-12-30T05:00:00Z"
    assert "stalled" in runway["summary"]

    rt = collect_release_train_status(tmp_path)
    assert rt["observed"] is True
    assert rt["current_version"] == "2.4.1"
    assert rt["last_released_version"] == "2.4.0"
    assert rt["train_status"] == "ready"
    assert rt["enabled"] is True
    assert "2.4.1" in rt["summary"]
    assert rt["updated_utc"] == "2026-12-30T04:50:00Z"

    ap = collect_autopilot_health(tmp_path)
    assert ap["observed"] is True
    assert ap["status"] == "healthy"
    assert ap["tick_latency_ms"] == 138.0
    assert ap["tick_count"] == 42
    assert ap["last_tick_utc"] == "2026-12-30T05:01:00Z"
    assert ap["can_spawn"] is True
    assert ap["error_count"] == 0
    assert ap["active_subsystems_count"] == 2
    assert "ms" in ap["summary"]

    roi = collect_cost_savings_roi(tmp_path)
    assert roi["observed"] is True
    # 3 completed capability_ledger rows (invoked skipped) + 2 smartscripts = 5
    assert roi["local_zero_cost_runs"] == 5
    assert roi["fast_triage_runs"] == 2
    assert roi["deep_reasoning_runs"] == 1
    assert roi["total_runs"] == 8
    assert roi["realized_spend_usd"] == pytest.approx(0.07, abs=1e-4)
    assert roi["cache_savings_usd"] == pytest.approx(0.0275, abs=1e-4)
    assert roi["window_label"] == "all recorded"
    assert "$0.0700" in roi["summary"]

    summary = collect_plain_english_summary(tmp_path)
    assert summary["schema_version"] == PLAIN_SUMMARY_SCHEMA_VERSION == "mission_control.summary.v2"
    assert summary["generated_utc"]
    for key in ("backlog_runway", "active_waves", "release_train", "autopilot_health", "cost_savings_roi"):
        assert key in summary


def test_autopilot_health_duration_ms_fallback(tmp_path: Path) -> None:
    _write_json(
        tmp_path / ".ops" / "autopilot_daemon.json",
        {
            "status": "running",
            "duration_ms": 250.5,
            "tick_count": 9,
            "last_errors": ["transient hiccup"],
        },
    )
    ap = collect_autopilot_health(tmp_path)
    assert ap["observed"] is True
    assert ap["tick_latency_ms"] == 250.5
    assert ap["error_count"] == 1
    assert "ms" in ap["summary"]
    assert "warning" in ap["summary"]


def test_collectors_empty_ops_honest_fallback(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)

    runway = collect_backlog_runway(tmp_path)
    assert runway["observed"] is False
    assert runway["total_items"] == 0
    assert runway["stale_in_progress"] == 0
    assert runway["starved_epics"] == 0
    assert runway["mega_epics_tracked"] == 0

    rt = collect_release_train_status(tmp_path)
    assert rt["observed"] is False
    assert rt["train_status"] == "unknown"

    ap = collect_autopilot_health(tmp_path)
    assert ap["observed"] is False
    assert ap["status"] == "idle"
    assert ap["tick_latency_ms"] is None
    assert ap["tick_count"] == 0

    roi = collect_cost_savings_roi(tmp_path)
    assert roi["observed"] is False
    assert roi["total_runs"] == 0
    assert roi["realized_spend_usd"] == 0.0
    assert roi["cache_savings_usd"] == 0.0

    summary = collect_plain_english_summary(tmp_path)
    rendered = render_plain_snapshot(summary, use_color=False)
    _assert_all_sections_present(rendered)
    _assert_no_leaked_jargon(rendered)


@pytest.mark.parametrize(
    "argv_prefix",
    [
        ["status", "--repo"],
        ["ui", "--snapshot", "--repo"],
    ],
)
def test_cli_plain_snapshot_realistic_ops_positive_and_negative(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv_prefix: list[str],
) -> None:
    _populate_realistic_ops(tmp_path)
    rc = cli_main([*argv_prefix, str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    _assert_all_sections_present(out)
    _assert_no_leaked_jargon(out)
    assert "ms" in out
    assert "2.4.1" in out
    assert "zero-cost local" in out


@pytest.mark.parametrize(
    "argv_prefix",
    [
        ["status", "--repo"],
        ["ui", "--snapshot", "--repo"],
    ],
)
def test_cli_plain_snapshot_empty_ops(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv_prefix: list[str],
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    rc = cli_main([*argv_prefix, str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    _assert_all_sections_present(out)
    _assert_no_leaked_jargon(out)


def test_sanitize_plain_english_strips_noise() -> None:
    noisy = (
        "Wave [L3-F3-1] [L0-ROOT] 11111111-2222-3333-4444-555555555555 "
        "sniper_test l2_worker_a #1894 #42 "
        "C:\\" + "Users\\alice\\repo\\.venv\\Lib\\site-packages\\fractalpus "
        "/" + "Users/alice/work/file.py /tmp/scratch.txt "
        "plugin_root schema_version legacy_org_config tick_latency_ms "
        "CID PCP BAI MAST S0 S1 S2 Healthy progress."
    )
    cleaned = _sanitize_plain_english(noisy)
    _assert_no_leaked_jargon(cleaned)
    assert "Healthy progress." in cleaned
    # Normal English words containing acronym substrings must survive
    assert _sanitize_plain_english("Decision assets look solid.") == "Decision assets look solid."


def test_run_snapshot_writes_plain_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _populate_realistic_ops(tmp_path)
    rc = run_snapshot(tmp_path, use_color=False)
    assert rc == 0
    out = capsys.readouterr().out
    _assert_all_sections_present(out)
    _assert_no_leaked_jargon(out)


def test_cli_ui_snapshot_json_parity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _populate_realistic_ops(tmp_path)
    rc = cli_main(["ui", "--snapshot", "--json", "--repo", str(tmp_path)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == SCHEMA_VERSION == "cockpit.snapshot.v1"
    for key in (
        "swarm",
        "substrates",
        "prs_ci",
        "smartscripts",
        "ghost_hands",
        "handoffs",
        "decisions",
        "worktrees",
        "cost",
        "backlog_runway",
        "release_train",
        "autopilot_health",
        "cost_savings_roi",
    ):
        assert key in payload

    direct = collect_snapshot(tmp_path, include_prs=False)
    for key in ("backlog_runway", "release_train", "autopilot_health", "cost_savings_roi"):
        assert key in direct


def test_cli_status_json_parity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _populate_realistic_ops(tmp_path)
    rc = cli_main(["status", "--json", "--repo", str(tmp_path)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, dict)
    assert payload


def test_cli_status_verbose_parity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _populate_realistic_ops(tmp_path)
    rc = cli_main(["status", "--verbose", "--repo", str(tmp_path)])
    # Legacy status --verbose exits 1 when MISSION.json is absent, 0 when present.
    assert rc in (0, 1)
    out = capsys.readouterr().out
    assert "Progress:" in out
    assert "Sources:" in out


def test_cli_ui_tui_once_no_prs_parity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _populate_realistic_ops(tmp_path)
    rc = cli_main(["ui", "--tui", "--once", "--no-prs", "--repo", str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "FRACTALPUS MISSION CONTROL" in out


def test_ui_snapshot_performance_under_2s(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _populate_realistic_ops(tmp_path)
    start = time.perf_counter()
    rc = cli_main(["ui", "--snapshot", "--repo", str(tmp_path)])
    elapsed = time.perf_counter() - start
    assert rc == 0
    assert elapsed < 2.0, f"ui --snapshot took {elapsed:.3f}s (budget: <2.0s)"
    out = capsys.readouterr().out
    _assert_all_sections_present(out)


def test_real_repo_smoke_if_ops_exists(capsys: pytest.CaptureFixture[str]) -> None:
    real_repo = Path(r"D:\Fractalpus")
    if not (real_repo / ".ops").is_dir():
        pytest.skip("D:\\Fractalpus\\.ops does not exist")
    start = time.perf_counter()
    rc = cli_main(["ui", "--snapshot", "--repo", str(real_repo)])
    elapsed = time.perf_counter() - start
    assert rc == 0
    assert elapsed < 2.0, f"real repo ui --snapshot took {elapsed:.3f}s (budget: <2.0s)"
    out = capsys.readouterr().out
    _assert_all_sections_present(out)
    _assert_no_leaked_jargon(out)
