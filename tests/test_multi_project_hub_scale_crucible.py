"""Behavioral tests for Multi-Project Hub 20-Repo Scale Stress Crucible (#4981)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.autopilot.hub_scale_crucible import (
    HUB_SCALE_SCHEMA_VERSION,
    _compute_sentinel_digest,
    _verify_cross_repo_isolation,
    run_hub_scale_crucible,
)
from fractalpus.commands import discover_commands


def test_hub_scale_crucible_20_repos_live() -> None:
    """Enroll 20 sterile temporary git repos into ONE Hub and verify scale invariants."""
    report = run_hub_scale_crucible(
        repo_count=20,
        ticks=3,
        max_rss_delta_mb=100.0,
        max_p95_ms=500.0,
        keep_temp=False,
    )

    assert report["schema_version"] == HUB_SCALE_SCHEMA_VERSION
    assert report["ok"] is True, f"Crucible failed: {report}"
    assert report["repo_count"] == 20
    assert report["enrolled_count"] == 20
    assert report["ticks_requested"] == 3
    assert report["ticks_executed"] == 60
    assert report["rss_delta_mb"] < 100.0
    assert report["rss_within_budget"] is True
    assert report["p95_tick_ms"] < 500.0
    assert report["latency_within_budget"] is True
    assert report["timeouts"] == 0
    assert report["zero_timeouts"] is True
    assert report["isolation_verified"] is True
    assert report["cross_repo_leaks"] == []
    assert report["temp_cleaned"] is True
    assert not Path(report["temp_root"]).exists()
    assert len(report["per_repo"]) == 20
    for rec in report["per_repo"]:
        assert rec["git_ok"] is True
        assert rec["enrolled"] is True
        assert rec["ticks_completed"] == 3
        assert rec["isolation_ok"] is True
        assert rec["leaked_sentinels"] == []
        assert rec["unexpected_files"] == []


def test_hub_scale_crucible_detects_cross_repo_leak(tmp_path: Path) -> None:
    """Cross-repo sentinel leakage must fail isolation verification."""
    specs = []
    for idx in (1, 2):
        repo_id = f"repo_{idx:03d}"
        repo_dir = tmp_path / repo_id
        repo_dir.mkdir(parents=True, exist_ok=True)
        token = f"SENTINEL-{repo_id}-deadbeef{idx}"
        digest = _compute_sentinel_digest(repo_id, token)
        (repo_dir / "README.md").write_text(f"# {repo_id}\n", encoding="utf-8")
        (repo_dir / "SENTINEL.json").write_text(
            json.dumps({"repo_id": repo_id, "token": token, "sha256": digest}),
            encoding="utf-8",
        )
        ops = repo_dir / ".ops"
        ops.mkdir(parents=True, exist_ok=True)
        (ops / "autopilot_daemon.json").write_text("{}", encoding="utf-8")
        (ops / "tick_1.json").write_text(
            json.dumps({"repo_id": repo_id, "tick": 1, "token": token, "sha256": digest}),
            encoding="utf-8",
        )
        specs.append(
            {
                "repo_id": repo_id,
                "repo_dir": repo_dir,
                "token": token,
                "sha256": digest,
            }
        )

    # Inject repo_001's sentinel token into repo_002's README.md
    (tmp_path / "repo_002" / "README.md").write_text(
        f"leaked: {specs[0]['token']}\n",
        encoding="utf-8",
    )

    ok, leaks, per_repo = _verify_cross_repo_isolation(specs, expected_ticks=1)
    assert ok is False
    assert len(leaks) == 1
    assert leaks[0]["target_repo"] == "repo_002"
    assert leaks[0]["source_repo"] == "repo_001"
    assert per_repo["repo_002"]["isolation_ok"] is False


def test_hub_scale_cli_live_entrypoint_json_and_human(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invoke the self-registered ``fractalpus hub-scale`` CLI cell in JSON and human modes."""
    commands = discover_commands()
    assert "hub-scale" in commands
    spec = commands["hub-scale"]

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    # JSON output mode
    args_json = parser.parse_args(["hub-scale", "--repos", "3", "--ticks", "2", "--json"])
    rc_json = spec.handler(args_json)
    assert rc_json == 0
    out_json = capsys.readouterr().out
    payload = json.loads(out_json)
    assert payload["schema_version"] == HUB_SCALE_SCHEMA_VERSION
    assert payload["ok"] is True
    assert payload["repo_count"] == 3
    assert payload["ticks_executed"] == 6
    assert payload["temp_cleaned"] is True

    # Plain-English summary mode
    args_human = parser.parse_args(["hub-scale", "--repos", "2", "--ticks", "1"])
    rc_human = spec.handler(args_human)
    assert rc_human == 0
    out_human = capsys.readouterr().out
    assert "hub-scale: PASS" in out_human
    assert "isolation_verified: True" in out_human
