"""Real-behavior tests for UW-3 (#6902 / #5758): scar-to-PR proposer and degraded organ split."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.commands.status_cmd import (
    build_status_triage_overlay,
    format_status_triage_lines,
    propose_scar_snipers,
)
from fractalpus.feedback.deep_synthesizer import (
    render_deep_feedback_markdown,
    synthesize_deep_feedback,
)


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_missing_ops_dir_is_fail_safe(tmp_path: Path) -> None:
    proposals = propose_scar_snipers(tmp_path)
    assert proposals == []

    overlay = build_status_triage_overlay(tmp_path)
    assert overlay["scar_sniper_proposals"] == []
    assert overlay["degraded_organs_count"] == {
        "live": 0,
        "historical": 0,
        "total_organs": 0,
        "total_records": 0,
    }

    lines = format_status_triage_lines(overlay)
    assert "live=0 historical=0 (records=0)" in lines[0]

    synth = synthesize_deep_feedback(tmp_path)
    assert synth["has_ops_dir"] is False
    assert synth["degraded_organs_count"] == {
        "live": 0,
        "historical": 0,
        "total_organs": 0,
        "total_records": 0,
    }
    md = render_deep_feedback_markdown(synth)
    assert "live=0, historical=0, total_records=0" in md


def test_scar_sniper_ranking_and_command_formatting(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    recent_ts = (now - timedelta(hours=2)).isoformat()
    older_ts = (now - timedelta(days=5)).isoformat()

    _write_jsonl(
        tmp_path / ".ops" / "scars.jsonl",
        [
            {"id": "s1", "summary": "sqlite database is locked", "occurrences": 2, "timestamp": older_ts},
            {"id": "s2", "summary": "canary probe timeout", "occurrences": 6, "timestamp": recent_ts},
            {"id": "s3", "summary": "windows powershell quoting issue", "occurrences": 3, "timestamp": recent_ts},
            {"id": "s4", "summary": "misc single failure", "occurrences": 1, "timestamp": older_ts},
        ],
    )

    proposals = propose_scar_snipers(tmp_path, limit=3)
    assert len(proposals) == 3

    # P0s come before P1s; within P0, canary_timeouts (6x) outranks plugin_lock_contention (2x).
    assert proposals[0]["family"] == "canary_timeouts"
    assert proposals[0]["priority"] == "P0"
    assert proposals[0]["occurrences"] == 6
    assert proposals[0]["rank"] == 1
    assert "fractalpus bus launch-sniper --slot scar-canary-timeouts" in proposals[0]["sniper_command"]

    assert proposals[1]["family"] == "plugin_lock_contention"
    assert proposals[1]["priority"] == "P0"
    assert proposals[1]["occurrences"] == 2
    assert proposals[1]["rank"] == 2

    assert proposals[2]["family"] == "cli_windows_ergonomics"
    assert proposals[2]["priority"] == "P1"
    assert proposals[2]["occurrences"] == 3
    assert proposals[2]["rank"] == 3


def test_degraded_organs_live_vs_historical_split(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    live_ts = (now - timedelta(hours=4)).isoformat()
    stale_ts = (now - timedelta(days=10)).isoformat()

    _write_jsonl(
        tmp_path / ".ops" / "degraded_organs.jsonl",
        [
            {"organ": "alpha_probe", "status": "degraded", "reason": "timeout", "timestamp": live_ts},
            {"organ": "beta_lock", "status": "degraded", "reason": "busy", "timestamp": stale_ts},
            {"organ": "gamma_auth", "status": "degraded", "reason": "401", "timestamp": live_ts},
            {"organ": "gamma_auth", "status": "recovered", "reason": "ok", "timestamp": live_ts},
        ],
    )

    overlay = build_status_triage_overlay(tmp_path, now=now)
    assert overlay["degraded_organs_count"] == {
        "live": 1,
        "historical": 1 + 1,  # beta_lock (stale) + gamma_auth (recovered)
        "total_organs": 3,
        "total_records": 4,
    }

    lines = format_status_triage_lines(overlay)
    assert "Degraded organs: live=1 historical=2 (records=4)" in lines[0]

    synth = synthesize_deep_feedback(tmp_path)
    assert synth["degraded_organs_count"] == {
        "live": 1,
        "historical": 2,
        "total_organs": 3,
        "total_records": 4,
    }
    assert len(synth["degraded_organs"]["live"]) == 1
    assert len(synth["degraded_organs"]["stale"]) == 2
    md = render_deep_feedback_markdown(synth)
    assert "degraded_organs_count" in md
    assert "live=1, historical=2, total_records=4" in md
