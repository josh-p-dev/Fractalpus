"""Behavioral tests for fractalpus.rsi.compounding_scorecard and its CLI cell."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.rsi.compounding_scorecard import (
    SCHEMA_VERSION,
    compute_compounding_scorecard,
    format_compounding_scorecard,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _populate_synthetic_repo(root: Path, now: datetime) -> None:
    ops = root / ".ops"
    ops.mkdir(parents=True, exist_ok=True)

    # S0 Blood / capability ledger (4 events)
    _write_jsonl(
        ops / "capability_ledger.jsonl",
        [
            {"utc": _iso(now - timedelta(minutes=30)), "organ": "native_blood", "status": "ok"},
            {"utc": _iso(now - timedelta(minutes=20)), "organ": "blood_hook", "status": "ok"},
            {"utc": _iso(now - timedelta(minutes=10)), "organ": "native_blood", "status": "ok"},
            {"utc": _iso(now - timedelta(minutes=5)), "organ": "blood_guard", "status": "ok"},
        ],
    )

    # S1 System-1 / Jev receipts (3 events)
    _write_jsonl(
        ops / "jev_receipts.jsonl",
        [
            {"utc": _iso(now - timedelta(minutes=25)), "system": "system1", "ok": True},
            {"utc": _iso(now - timedelta(minutes=15)), "system": "jev", "ok": True},
            {"utc": _iso(now - timedelta(minutes=8)), "system": "system1", "ok": True},
        ],
    )

    # S2 Fast-Floor & S2 Swarm via tier_outcomes (2 fast-floor, 1 swarm)
    _write_jsonl(
        ops / "tier_outcomes.jsonl",
        [
            {
                "utc": _iso(now - timedelta(minutes=40)),
                "tier": "deepseek_floor",
                "success": True,
                "latency_ms": 120.0,
            },
            {
                "utc": _iso(now - timedelta(minutes=35)),
                "tier": "fast_floor",
                "success": True,
                "latency_ms": 110.0,
            },
            {
                "utc": _iso(now - timedelta(minutes=12)),
                "tier": "swarm_l3",
                "success": True,
                "latency_ms": 450.0,
            },
        ],
    )

    # Routing ledger learning curve: early window lower accuracy & higher latency,
    # recent window higher accuracy & lower latency.
    routing_rows: list[dict[str, object]] = []
    for i in range(6):
        routing_rows.append(
            {
                "utc": _iso(now - timedelta(hours=10 - i)),
                "tier": "fast_floor" if i % 2 == 0 else "worker_swarm",
                "correct": i % 2 == 0,
                "latency_ms": 300.0,
            }
        )
    for i in range(6):
        routing_rows.append(
            {
                "utc": _iso(now - timedelta(hours=4 - i * 0.5)),
                "tier": "fast_floor" if i % 2 == 0 else "worker_swarm",
                "correct": True,
                "latency_ms": 120.0,
            }
        )
    _write_jsonl(ops / "routing_ledger.jsonl", routing_rows)

    # Degraded organs: 2 expired (one `utc`, one `ts`), 0 active -> zero_rot True
    _write_jsonl(
        ops / "degraded_organs.jsonl",
        [
            {
                "utc": _iso(now - timedelta(hours=48)),
                "organ": "old_utc_organ",
                "reason": "transient timeout",
            },
            {
                "ts": _iso(now - timedelta(hours=36)),
                "organ": "old_ts_organ",
                "reason": "stale lock",
            },
        ],
    )

    # Organ activation audit + history for consecutive full streak
    audit = {
        "utc": _iso(now - timedelta(minutes=2)),
        "active_count": 10,
        "total_count": 10,
        "organs": {f"organ_{i}": True for i in range(10)},
    }
    (ops / "organ_activation_audit.json").write_text(json.dumps(audit), encoding="utf-8")
    _write_jsonl(
        ops / "organ_activation_audit.jsonl",
        [
            {"utc": _iso(now - timedelta(days=4)), "active_count": 8, "total_count": 10},
            {"utc": _iso(now - timedelta(days=3)), "active_count": 10, "total_count": 10},
            {"utc": _iso(now - timedelta(days=2)), "active_count": 10, "total_count": 10},
            {"utc": _iso(now - timedelta(days=1)), "active_count": 10, "total_count": 10},
        ],
    )

    # SmartScript packs, graduations, and depot promotions
    packs_dir = root / "smartscripts" / "packs"
    packs_dir.mkdir(parents=True, exist_ok=True)
    for name in ("alpha", "beta", "gamma"):
        (packs_dir / f"{name}.smartscript.json").write_text(
            json.dumps({"name": name, "version": "1.0"}), encoding="utf-8"
        )

    _write_jsonl(
        ops / "smartscript_graduation.jsonl",
        [
            {"utc": _iso(now - timedelta(days=20)), "script": "legacy_pack"},
            {"utc": _iso(now - timedelta(days=5)), "script": "alpha"},
            {"utc": _iso(now - timedelta(days=2)), "script": "beta"},
            {"utc": _iso(now - timedelta(hours=6)), "script": "gamma"},
        ],
    )
    _write_jsonl(
        ops / "smartscript_depot.jsonl",
        [
            {"utc": _iso(now - timedelta(days=3)), "script": "alpha", "action": "promote"},
            {"utc": _iso(now - timedelta(days=1)), "script": "beta", "action": "promote"},
        ],
    )


def test_populated_scorecard_latency_under_100ms(tmp_path: Path) -> None:
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    _populate_synthetic_repo(tmp_path, now)

    scorecard = compute_compounding_scorecard(tmp_path, now_utc=now)

    assert scorecard["schema_version"] == SCHEMA_VERSION
    assert isinstance(scorecard["elapsed_ms"], (int, float))
    assert scorecard["elapsed_ms"] < 100.0


def test_four_system_share_populated_sums_to_100(tmp_path: Path) -> None:
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    _populate_synthetic_repo(tmp_path, now)

    scorecard = compute_compounding_scorecard(tmp_path, now_utc=now)
    systems = scorecard["four_system_share"]["systems"]

    required_keys = {"s0_blood", "s1_jev", "s2_deepseek_floor", "s2_swarm"}
    for key in required_keys:
        assert key in systems

    total_count = sum(s["count"] for s in systems.values())
    total_pct = sum(s["share_pct"] for s in systems.values())

    assert total_count > 0
    assert systems["s0_blood"]["count"] == 4
    assert systems["s1_jev"]["count"] == 3
    assert systems["s2_deepseek_floor"]["count"] >= 2
    assert systems["s2_swarm"]["count"] >= 1
    assert abs(total_pct - 100.0) < 0.2

    for sys_entry in systems.values():
        assert sys_entry["source_path"]
        assert sys_entry["sample_count"] == sys_entry["count"]

    rendered = format_compounding_scorecard(scorecard)
    assert "[unmeasured]" not in rendered.lower()


def test_empty_repo_reports_zero_without_unmeasured(tmp_path: Path) -> None:
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

    scorecard = compute_compounding_scorecard(tmp_path, now_utc=now)
    systems = scorecard["four_system_share"]["systems"]

    for key in ("s0_blood", "s1_jev", "s2_deepseek_floor", "s2_swarm"):
        entry = systems[key]
        assert entry["count"] == 0
        assert entry["share_pct"] == 0.0
        assert entry["sample_count"] == 0
        assert entry["source_path"]

    rendered = format_compounding_scorecard(scorecard)
    assert "[unmeasured]" not in rendered.lower()
    assert "[unmeasured]" not in json.dumps(scorecard).lower()


def test_organ_activation_audit_streak(tmp_path: Path) -> None:
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    _populate_synthetic_repo(tmp_path, now)

    scorecard = compute_compounding_scorecard(tmp_path, now_utc=now)
    audit = scorecard["organ_activation_audit"]

    assert audit["present"] is True
    assert audit["active_count"] == 10
    assert audit["total_count"] == 10
    assert audit["all_active_live"] is True
    assert audit["consecutive_full_streak"] >= 3
    assert audit["source_path"]


def test_degraded_organs_zero_rot_utc_and_ts(tmp_path: Path) -> None:
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)

    # Case 1: empty file -> zero_rot True
    (ops / "degraded_organs.jsonl").write_text("", encoding="utf-8")
    empty_sc = compute_compounding_scorecard(tmp_path, now_utc=now)
    assert empty_sc["degraded_organs"]["zero_rot"] is True
    assert empty_sc["degraded_organs"]["active_count"] == 0

    # Case 2: only expired entries (both `utc` and `ts` keys) -> zero_rot True
    _write_jsonl(
        ops / "degraded_organs.jsonl",
        [
            {"utc": _iso(now - timedelta(hours=30)), "organ": "expired_utc"},
            {"ts": _iso(now - timedelta(hours=25)), "organ": "expired_ts"},
        ],
    )
    expired_sc = compute_compounding_scorecard(tmp_path, now_utc=now)
    assert expired_sc["degraded_organs"]["zero_rot"] is True
    assert expired_sc["degraded_organs"]["active_count"] == 0

    # Case 3: mix of expired and active (both `utc` and `ts` keys) -> zero_rot False
    _write_jsonl(
        ops / "degraded_organs.jsonl",
        [
            {"utc": _iso(now - timedelta(hours=30)), "organ": "expired_utc"},
            {"utc": _iso(now - timedelta(hours=2)), "organ": "active_utc"},
            {"ts": _iso(now - timedelta(minutes=45)), "organ": "active_ts"},
        ],
    )
    active_sc = compute_compounding_scorecard(tmp_path, now_utc=now)
    degraded = active_sc["degraded_organs"]
    assert degraded["zero_rot"] is False
    assert degraded["active_count"] == 2
    assert "active_utc" in degraded["active_organs"]
    assert "active_ts" in degraded["active_organs"]
    assert "expired_utc" not in degraded["active_organs"]


def test_routing_ledger_samples_learning_curve(tmp_path: Path) -> None:
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    _populate_synthetic_repo(tmp_path, now)

    scorecard = compute_compounding_scorecard(tmp_path, now_utc=now)
    curve = scorecard["routing_ledger_samples"]

    assert curve["present"] is True
    assert curve["sample_count"] == 12
    assert curve["accuracy_delta"] > 0.0
    assert curve["latency_delta_ms"] < 0.0
    assert curve["trend"] == "improving"


def test_smartscript_graduation_velocity(tmp_path: Path) -> None:
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    _populate_synthetic_repo(tmp_path, now)

    scorecard = compute_compounding_scorecard(tmp_path, now_utc=now)
    ss = scorecard["smartscript_graduation"]

    assert ss["active_packs"] == 3
    assert ss["graduated_count"] == 4
    assert ss["depot_promotions"] == 2
    assert ss["recent_7d_graduations"] == 3
    assert ss["graduation_rate_per_day"] > 0.0
    assert ss["graduation_rate_per_week"] >= 3.0


def test_cli_json_and_human_synthetic_repo(tmp_path: Path) -> None:
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    _populate_synthetic_repo(tmp_path, now)

    json_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "compounding-scorecard",
            "--repo",
            str(tmp_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert json_proc.returncode == 0, json_proc.stderr
    payload = json.loads(json_proc.stdout)
    assert payload["schema_version"] == SCHEMA_VERSION
    assert "four_system_share" in payload
    assert "degraded_organs" in payload
    assert "organ_activation_audit" in payload
    assert "routing_ledger_samples" in payload
    assert "smartscript_graduation" in payload

    human_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "rsi-scorecard",
            "--repo",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert human_proc.returncode == 0, human_proc.stderr
    assert "[unmeasured]" not in human_proc.stdout.lower()
    assert len(human_proc.stdout.strip()) > 0


def test_cli_against_real_repo_root() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "compounding-scorecard",
            "--repo",
            str(REPO_ROOT),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == SCHEMA_VERSION
    assert isinstance(payload["elapsed_ms"], (int, float))
    assert "[unmeasured]" not in proc.stdout.lower()


def test_discovered_command_entrypoint_executes_live(
    tmp_path: Path, capsys
) -> None:
    import argparse

    from fractalpus.commands import compounding_scorecard_cmd, discover_commands

    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    _populate_synthetic_repo(tmp_path, now)

    registry = discover_commands()
    assert "compounding-scorecard" in registry
    spec = registry["compounding-scorecard"]
    assert spec.handler is compounding_scorecard_cmd.cmd_compounding_scorecard

    rc = spec.handler(argparse.Namespace(repo=tmp_path, json=True))
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["four_system_share"]["total_events"] > 0
    assert payload["organ_activation_audit"]["active_count"] == 10
