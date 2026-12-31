"""End-to-end tests for fractalpus.vitals.degraded_organs_drilldown."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.vitals import (
    DRILLDOWN_SCHEMA_VERSION,
    DegradedOrganDiagnostic,
    collect_degraded_organs_drilldown,
    format_degraded_organs_json,
    format_degraded_organs_plain,
    format_vitals_banner,
)

_EXPECTED_FIELDS = frozenset(
    {
        "organ_name",
        "severity",
        "root_cause",
        "last_healthy_utc",
        "remediation_cmd",
        "source_receipt",
    }
)
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        row if isinstance(row, str) else json.dumps(row, separators=(",", ":"))
        for row in rows
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_exports_import_cleanly_from_vitals_package() -> None:
    """Public drilldown symbols are exported and usable from fractalpus.vitals."""
    diag = DegradedOrganDiagnostic(
        organ_name="demo_organ",
        severity="OPEN",
        root_cause="simulated open breaker",
        last_healthy_utc="2026-01-01T00:00:00Z",
        remediation_cmd="fractalpus doctor",
        source_receipt=".ops/circuit_breakers.json",
    )
    assert diag.severity == "critical"
    assert isinstance(DRILLDOWN_SCHEMA_VERSION, str) and DRILLDOWN_SCHEMA_VERSION
    assert callable(collect_degraded_organs_drilldown)
    assert callable(format_degraded_organs_json)
    assert callable(format_degraded_organs_plain)


def test_healthy_state_returns_empty_and_clean_renderings(tmp_path: Path) -> None:
    """Missing files, empty dirs, healthy reports, and resolved/expired rows produce []."""
    assert collect_degraded_organs_drilldown() == []
    assert collect_degraded_organs_drilldown(ops_dir=tmp_path / "missing_ops") == []

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "daemons").mkdir()

    _write_json(
        ops_dir / "vitals_report.json",
        {
            "status": "ok",
            "health_state": "healthy",
            "alarms": [],
            "checks": {"board": {"ok": True, "status": "healthy"}},
            "observer": {"health_state": "healthy"},
        },
    )
    _write_json(
        ops_dir / "circuit_breakers.json",
        {
            "breakers": {
                "jev_router": {"state": "closed", "consecutive_failures": 0},
                "bus_transport": {"status": "healthy"},
            }
        },
    )
    _write_json(
        ops_dir / "capability_manifest.json",
        {
            "updated_utc": "2026-12-31T06:00:00Z",
            "ttl_seconds": 86400,
            "capabilities": {
                "ghost_hands": {"status": "active", "ok": True},
            },
        },
    )
    _write_json(
        ops_dir / "autopilot_status.json",
        {"daemon": "autopilot", "status": "running", "ok": True, "healthy": True},
    )
    _write_jsonl(
        ops_dir / "degraded_organs.jsonl",
        [
            {"organ": "resolved_organ", "status": "resolved", "error": "old glitch"},
            {"organ": "expired_organ", "expired": True, "error": "stale row"},
            {"organ": "healthy_organ", "status": "healthy", "error": "none"},
            {"organ": "flag_resolved", "resolved": True, "error_type": "TimeoutError"},
        ],
    )

    now = datetime(2026, 12, 31, 7, 0, 0, tzinfo=timezone.utc)
    result = collect_degraded_organs_drilldown(
        ops_dir=ops_dir,
        repo_root=tmp_path,
        now_utc=now,
    )
    assert result == []

    plain = format_degraded_organs_plain(result)
    assert "0 degraded organs" in plain.lower()
    assert "{" not in plain and "}" not in plain

    parsed = json.loads(format_degraded_organs_json(result))
    assert parsed["schema_version"] == DRILLDOWN_SCHEMA_VERSION
    assert parsed["count"] == 0
    assert parsed["items"] == []


def test_circuit_breaker_ledger_and_jsonl(tmp_path: Path) -> None:
    """Open/tripped and half_open breakers are surfaced from JSON and JSONL ledgers."""
    ops_dir = tmp_path / ".ops"
    _write_json(
        ops_dir / "circuit_breakers.json",
        {
            "breakers": {
                "jev_api": {
                    "state": "open",
                    "consecutive_failures": 5,
                    "last_error": "HTTP 429 rate limited",
                    "last_healthy_utc": "2026-12-30T10:00:00Z",
                },
                "ghost_hands": {
                    "state": "half_open",
                    "failure_count": 2,
                    "reason": "probing window capture",
                },
                "healthy_breaker": {
                    "state": "closed",
                    "consecutive_failures": 0,
                },
            }
        },
    )
    _write_jsonl(
        ops_dir / "circuit_breakers.jsonl",
        [
            {
                "organ": "release_train",
                "tripped": True,
                "reason": "lock timeout",
                "last_ok_utc": "2026-12-30T08:00:00Z",
            },
            {
                "organ": "closed_jsonl_breaker",
                "state": "closed",
            },
        ],
    )

    items = collect_degraded_organs_drilldown(ops_dir=ops_dir, repo_root=tmp_path)
    by_name = {item.organ_name: item for item in items}

    assert set(by_name) == {"jev_api", "ghost_hands", "release_train"}

    jev = by_name["jev_api"]
    assert jev.severity == "critical"
    assert "open" in jev.root_cause
    assert "5 failure(s)" in jev.root_cause
    assert "HTTP 429 rate limited" in jev.root_cause
    assert jev.last_healthy_utc == "2026-12-30T10:00:00Z"
    assert ".ops/circuit_breakers.json" in jev.source_receipt

    gh = by_name["ghost_hands"]
    assert gh.severity == "degraded"
    assert "half_open" in gh.root_cause
    assert "probing window capture" in gh.root_cause
    assert gh.remediation_cmd == "fractalpus capabilities --verify-live"

    train = by_name["release_train"]
    assert train.severity == "critical"
    assert "lock timeout" in train.root_cause
    assert train.last_healthy_utc == "2026-12-30T08:00:00Z"
    assert train.remediation_cmd == "fractalpus train lock-status"
    assert ".ops/circuit_breakers.jsonl" in train.source_receipt


def test_stale_manifests_and_organ_activation_audit(tmp_path: Path) -> None:
    """Stale/expired manifests and SHADOW_ONLY/BYPASSED organs are detected."""
    ops_dir = tmp_path / ".ops"
    now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)

    _write_json(
        ops_dir / "capability_manifest.json",
        {
            "updated_utc": "2026-12-28T00:00:00Z",
            "ttl_seconds": 3600,
            "capabilities": {
                "fresh_cap": {"status": "active", "ok": True},
            },
        },
    )
    _write_json(
        ops_dir / "organ_manifest.json",
        {
            "stale": True,
            "updated_utc": "2026-12-31T11:30:00Z",
        },
    )
    _write_json(
        ops_dir / "capabilities_manifest.json",
        {
            "expires_utc": "2026-12-31T10:00:00Z",
        },
    )
    _write_json(
        ops_dir / "organ_activation_audit.json",
        {
            "updated_utc": "2026-12-31T11:55:00Z",
            "organs": {
                "router_shadow": {
                    "classification": "SHADOW_ONLY",
                    "detail": "never mutated runtime routing",
                },
                "guard_bypassed": {
                    "state": "BYPASSED",
                    "reason": "feature flag skipped check",
                },
                "live_organ": {
                    "classification": "EFFECTIVE",
                },
            },
        },
    )

    items = collect_degraded_organs_drilldown(
        ops_dir=ops_dir,
        repo_root=tmp_path,
        now_utc=now,
    )
    by_name = {item.organ_name: item for item in items}

    assert "fresh_cap" not in by_name
    assert "live_organ" not in by_name
    assert "organ_activation_audit" not in by_name

    cap = by_name["capability_manifest"]
    assert cap.severity == "warning"
    assert "stale" in cap.root_cause.lower()
    assert cap.last_healthy_utc == "2026-12-28T00:00:00Z"
    assert cap.remediation_cmd == "fractalpus capabilities --verify-live"

    om = by_name["organ_manifest"]
    assert om.severity == "warning"
    assert "stale=true" in om.root_cause.lower()

    cm = by_name["capabilities_manifest"]
    assert cm.severity == "warning"
    assert "expired" in cm.root_cause.lower()

    shadow = by_name["router_shadow"]
    assert shadow.severity == "degraded"
    assert "never mutated runtime routing" in shadow.root_cause

    bypassed = by_name["guard_bypassed"]
    assert bypassed.severity == "degraded"
    assert "feature flag skipped check" in bypassed.root_cause


def test_active_degraded_organs_jsonl_matches_bus_deps_schema(tmp_path: Path) -> None:
    """Rows matching bus_cells/_deps.py schema surface while resolved/expired are skipped."""
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / "degraded_organs.jsonl",
        [
            {
                "utc": "2026-12-31T06:00:00Z",
                "organ": "fractalpus.bus_cells.supervisor",
                "context": "lazy_import",
                "error_type": "ImportError",
                "error": "No module named 'missing_dep'",
                "count": 3,
            },
            {
                "utc": "2026-12-31T06:05:00Z",
                "organ": "board_sync",
                "context": "gh_api",
                "error_type": "DegradedOrganWarning",
                "error": "secondary rate limit",
                "count": 1,
            },
            {
                "utc": "2026-12-31T06:10:00Z",
                "organ": "old_resolved_organ",
                "context": "startup",
                "error_type": "TimeoutError",
                "error": "recovered",
                "count": 2,
                "resolved": True,
            },
            {
                "utc": "2026-12-31T06:11:00Z",
                "organ": "old_expired_organ",
                "context": "startup",
                "error_type": "RuntimeError",
                "error": "expired",
                "count": 1,
                "expired": True,
            },
            {
                "utc": "2026-12-31T06:12:00Z",
                "organ": "marked_healthy_organ",
                "status": "ok",
                "error": "ignored",
            },
        ],
    )

    items = collect_degraded_organs_drilldown(ops_dir=ops_dir, repo_root=tmp_path)
    by_name = {item.organ_name: item for item in items}

    assert set(by_name) == {"fractalpus.bus_cells.supervisor", "board_sync"}

    sup = by_name["fractalpus.bus_cells.supervisor"]
    assert sup.severity == "critical"
    assert "ImportError: No module named 'missing_dep'" in sup.root_cause
    assert "context=lazy_import" in sup.root_cause
    assert "occurrences=3" in sup.root_cause
    assert sup.remediation_cmd == "fractalpus bus directory"
    assert sup.source_receipt == ".ops/degraded_organs.jsonl"

    board = by_name["board_sync"]
    assert board.severity == "degraded"
    assert "DegradedOrganWarning: secondary rate limit" in board.root_cause
    assert "context=gh_api" in board.root_cause
    assert "occurrences=" not in board.root_cause
    assert board.remediation_cmd == "python scripts/gh_board.py audit --json"


def test_daemon_receipts_surface_unhealthy_daemons(tmp_path: Path) -> None:
    """autopilot_status.json and daemons/*.json surface failed/stopped/crashed daemons."""
    ops_dir = tmp_path / ".ops"
    _write_json(
        ops_dir / "autopilot_status.json",
        {
            "daemon": "autopilot",
            "status": "crashed",
            "error": "unhandled OSError on lock acquisition",
            "last_healthy_utc": "2026-12-31T05:00:00Z",
        },
    )
    _write_json(
        ops_dir / "daemons" / "heartbeat_worker.json",
        {
            "name": "heartbeat_worker",
            "status": "stopped",
            "reason": "missed 4 consecutive heartbeats",
        },
    )
    _write_json(
        ops_dir / "daemons" / "release_train_daemon.json",
        {
            "name": "release_train_daemon",
            "status": "failed",
            "ok": False,
            "detail": "exit code 1",
        },
    )
    _write_json(
        ops_dir / "daemons" / "healthy_daemon.json",
        {
            "name": "healthy_daemon",
            "status": "running",
            "ok": True,
            "healthy": True,
        },
    )

    items = collect_degraded_organs_drilldown(ops_dir=ops_dir, repo_root=tmp_path)
    by_name = {item.organ_name: item for item in items}

    assert set(by_name) == {"autopilot", "heartbeat_worker", "release_train_daemon"}

    auto = by_name["autopilot"]
    assert auto.severity == "critical"
    assert "unhandled OSError" in auto.root_cause
    assert auto.last_healthy_utc == "2026-12-31T05:00:00Z"
    assert auto.remediation_cmd == "fractalpus autopilot status"

    hb = by_name["heartbeat_worker"]
    assert hb.severity == "degraded"
    assert "missed 4 consecutive heartbeats" in hb.root_cause
    assert hb.remediation_cmd == "fractalpus autopilot status"

    train = by_name["release_train_daemon"]
    assert train.severity == "critical"
    assert "exit code 1" in train.root_cause
    assert train.remediation_cmd == "fractalpus train lock-status"


def test_corrupt_json_non_dict_and_bad_jsonl_do_not_crash(tmp_path: Path) -> None:
    """Truncated JSON, non-dict JSON, and corrupt JSONL lines are safely skipped."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    (ops_dir / "vitals_report.json").write_text("{truncated json", encoding="utf-8")
    (ops_dir / "circuit_breakers.json").write_text("[1, 2, 3]", encoding="utf-8")
    (ops_dir / "capability_manifest.json").write_text('"just a string"', encoding="utf-8")
    (ops_dir / "daemons").mkdir()
    (ops_dir / "daemons" / "broken.json").write_text("42", encoding="utf-8")

    _write_jsonl(
        ops_dir / "degraded_organs.jsonl",
        [
            "{not valid json",
            "[1, 2, 3]",
            '"a string line"',
            "",
            {
                "organ": "survivor_organ",
                "error_type": "RuntimeError",
                "error": "valid row after corrupt lines",
            },
        ],
    )
    _write_json(
        ops_dir / "autopilot_status.json",
        {"daemon": "autopilot", "status": "stopped", "reason": "valid receipt"},
    )

    items = collect_degraded_organs_drilldown(ops_dir=ops_dir, repo_root=tmp_path)
    by_name = {item.organ_name: item for item in items}

    assert set(by_name) == {"survivor_organ", "autopilot"}
    assert "valid row after corrupt lines" in by_name["survivor_organ"].root_cause
    assert "valid receipt" in by_name["autopilot"].root_cause


def test_deduplication_merging_and_deterministic_sorting(tmp_path: Path) -> None:
    """Same organ across sources merges cleanly and sorts by severity then organ name."""
    ops_dir = tmp_path / ".ops"
    _write_json(
        ops_dir / "vitals_report.json",
        {
            "alarms": [
                {
                    "code": "ALPHA_WARN",
                    "organ": "alpha_organ",
                    "severity": "warning",
                    "detail": "minor latency spike",
                    "last_healthy_utc": "2026-12-30T01:00:00Z",
                    "remediation": "",
                }
            ]
        },
    )
    _write_json(
        ops_dir / "circuit_breakers.json",
        {
            "breakers": {
                "alpha_organ": {
                    "state": "open",
                    "reason": "upstream outage",
                    "last_healthy_utc": "2026-12-31T02:00:00Z",
                    "remediation": "fractalpus alpha repair",
                },
                "zeta_critical": {
                    "state": "open",
                    "reason": "fatal crash",
                },
            }
        },
    )
    _write_jsonl(
        ops_dir / "degraded_organs.jsonl",
        [
            {
                "organ": "beta_degraded",
                "severity": "degraded",
                "error": "retry storm",
            },
            {
                "organ": "aaa_warning",
                "severity": "warning",
                "error": "minor drift",
            },
        ],
    )

    items = collect_degraded_organs_drilldown(ops_dir=ops_dir, repo_root=tmp_path)

    # Order: critical (alpha_organ, zeta_critical), degraded (beta_degraded), warning (aaa_warning)
    assert [(i.severity, i.organ_name) for i in items] == [
        ("critical", "alpha_organ"),
        ("critical", "zeta_critical"),
        ("degraded", "beta_degraded"),
        ("warning", "aaa_warning"),
    ]

    merged = items[0]
    assert merged.severity == "critical"
    assert "minor latency spike" in merged.root_cause
    assert "upstream outage" in merged.root_cause
    assert merged.last_healthy_utc == "2026-12-31T02:00:00Z"
    assert merged.remediation_cmd == "fractalpus alpha repair"
    assert ".ops/circuit_breakers.json" in merged.source_receipt
    assert ".ops/vitals_report.json" in merged.source_receipt


def test_dual_rendering_json_schema_and_clean_plain_output(tmp_path: Path) -> None:
    """JSON renderer emits all 6 fields; plain renderer is readable with no JSON/UUID soup."""
    ops_dir = tmp_path / ".ops"
    _write_json(
        ops_dir / "circuit_breakers.json",
        {
            "breakers": {
                "ghost_hands": {
                    "state": "open",
                    "reason": "capture handle unavailable",
                    "last_healthy_utc": "2026-12-31T04:15:00Z",
                }
            }
        },
    )

    items = collect_degraded_organs_drilldown(ops_dir=ops_dir, repo_root=tmp_path)
    json_text = format_degraded_organs_json(items)
    payload = json.loads(json_text)

    assert payload["schema_version"] == DRILLDOWN_SCHEMA_VERSION
    assert payload["count"] == 1
    assert len(payload["items"]) == 1
    entry = payload["items"][0]
    assert set(entry) == _EXPECTED_FIELDS
    assert entry["organ_name"] == "ghost_hands"
    assert entry["severity"] == "critical"
    assert "capture handle unavailable" in entry["root_cause"]
    assert entry["last_healthy_utc"] == "2026-12-31T04:15:00Z"
    assert entry["remediation_cmd"] == "fractalpus capabilities --verify-live"
    assert entry["source_receipt"] == ".ops/circuit_breakers.json"

    plain = format_degraded_organs_plain(items)
    assert "Degraded organs (1):" in plain
    assert "[CRITICAL] ghost_hands" in plain
    assert "Why: " in plain and "capture handle unavailable" in plain
    assert "Last healthy: 2026-12-31T04:15:00Z" in plain
    assert "Fix: fractalpus capabilities --verify-live" in plain
    assert "Source: .ops/circuit_breakers.json" in plain
    assert "{" not in plain and "}" not in plain
    assert _UUID_RE.search(plain) is None


def test_format_vitals_banner_live_seam_and_zero_drift(tmp_path: Path) -> None:
    """format_vitals_banner surfaces drilldown when degraded and stays clean otherwise."""
    healthy_report = {"status": "ok", "alarms": []}

    # ops_dir=None produces zero output drift on a healthy report.
    assert format_vitals_banner(healthy_report) == ""

    # Healthy ops_dir produces no degraded-organs drilldown section.
    healthy_ops = tmp_path / "healthy_ops"
    healthy_ops.mkdir()
    healthy_banner = format_vitals_banner(healthy_report, ops_dir=healthy_ops)
    assert "Degraded organs (" not in healthy_banner

    # Degraded ops_dir surfaces drilldown right inside the banner.
    degraded_ops = tmp_path / "degraded_ops"
    _write_json(
        degraded_ops / "autopilot_status.json",
        {
            "daemon": "autopilot",
            "status": "crashed",
            "error": "heartbeat loop exited",
            "last_healthy_utc": "2026-12-31T03:00:00Z",
        },
    )
    degraded_banner = format_vitals_banner(healthy_report, ops_dir=degraded_ops)
    assert "Degraded organs (1):" in degraded_banner
    assert "[CRITICAL] autopilot" in degraded_banner
    assert "heartbeat loop exited" in degraded_banner
    assert "Fix: fractalpus autopilot status" in degraded_banner
