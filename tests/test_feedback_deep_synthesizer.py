"""Tests for rich ``--depth deep`` feedback report synthesizer and collector wiring."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.feedback.collector import build_feedback_draft, collect_ops_signals
from fractalpus.feedback.deep_synthesizer import (
    render_deep_feedback_markdown,
    synthesize_deep_feedback,
)


def _synthetic_win_path() -> str:
    return "C:" + "\\Users\\" + "dev_fixture_user" + "\\Projects\\secret-repo\\config.py"


def _synthetic_token() -> str:
    return "sk-" + "live-" + "9876543210abcdef1234567890abcdef"


def _synthetic_email() -> str:
    return "fixture.owner" + "@" + "example-corp.test"


def _seed_rich_ops_telemetry(repo_root: Path) -> None:
    ops = repo_root / ".ops"
    (ops / "rsi").mkdir(parents=True, exist_ok=True)
    (ops / "autopilot").mkdir(parents=True, exist_ok=True)
    (ops / "scars").mkdir(parents=True, exist_ok=True)

    win_path = _synthetic_win_path()
    token = _synthetic_token()
    email = _synthetic_email()

    triaged = {
        "scars": [
            {
                "id": "scar-1",
                "title": f"Plugin lock contention on sqlite store at {win_path}",
                "occurrences": 7,
            },
            {
                "id": "scar-2",
                "title": f"PreInvocation hook guard denied L1 edit (contact {email})",
                "frequency": 4,
            },
            {
                "id": "scar-3",
                "title": f"stripped_path_canary timeout with token {token}",
                "occurrences": 2,
            },
        ]
    }
    (ops / "rsi" / "scars_triaged_latest.json").write_text(
        json.dumps(triaged, indent=2),
        encoding="utf-8",
    )

    (ops / "scars.jsonl").write_text(
        json.dumps({"id": "scar-4", "summary": "DONE.json board drift on sub-issue"}) + "\n",
        encoding="utf-8",
    )

    friction_lines = [
        {"event": "hook_guard", "message": "PreInvocation hook guard denied write"},
        {"event": "shell", "message": "PowerShell 5.1 quoting failed on && chain"},
        {"event": "shell", "message": "pwsh quoting mismatch in test runner"},
        {"event": "shell", "message": "PowerShell quoting error on nested arg"},
        {"event": "probe", "message": "stripped_path_canary latency spike timeout"},
        {"event": "git", "message": "stale worktree prune required"},
    ]
    (ops / "friction_events.jsonl").write_text(
        "\n".join(json.dumps(row) for row in friction_lines) + "\n",
        encoding="utf-8",
    )
    (ops / "autopilot" / "runs.jsonl").write_text(
        json.dumps({"event": "lock", "message": "plugin lock contention during autopilot"}) + "\n",
        encoding="utf-8",
    )

    now = datetime.now(timezone.utc)
    recent_ts = (now - timedelta(hours=3)).isoformat()
    stale_ts = (now - timedelta(days=10)).isoformat()
    recovered_ts = (now - timedelta(hours=1)).isoformat()

    degraded_rows = [
        {
            "organ": "canary_probe",
            "reason": f"stripped_path_canary timeout at {win_path}",
            "status": "degraded",
            "timestamp": recent_ts,
        },
        {
            "organ": "legacy_indexer",
            "reason": "old sqlite lock contention",
            "status": "degraded",
            "timestamp": stale_ts,
        },
        {
            "organ": "bus_dispatcher",
            "reason": "transient timeout",
            "status": "degraded",
            "timestamp": (now - timedelta(hours=5)).isoformat(),
        },
        {
            "organ": "bus_dispatcher",
            "reason": "probe passed",
            "status": "healthy",
            "timestamp": recovered_ts,
        },
    ]
    (ops / "degraded_organs.jsonl").write_text(
        "\n".join(json.dumps(row) for row in degraded_rows) + "\n",
        encoding="utf-8",
    )


def test_deep_feedback_synthesizer_rich_telemetry_and_redaction(tmp_path: Path) -> None:
    _seed_rich_ops_telemetry(tmp_path)

    signals = collect_ops_signals(tmp_path, depth="deep")
    assert "deep_synthesis" in signals
    synthesis = signals["deep_synthesis"]

    families = synthesis["scar_families"]
    assert len(families) >= 4
    counts = [item["occurrences"] for item in families]
    assert counts == sorted(counts, reverse=True)
    assert families[0]["family"] == "plugin_lock_contention"
    assert families[0]["occurrences"] == 7
    assert families[1]["family"] == "hook_guard_denials"
    assert families[1]["occurrences"] == 4

    ergo = synthesis["ergonomics"]
    assert ergo["total_events_analyzed"] == 7
    assert ergo["category_counts"]["powershell_quoting"] == 3
    assert ergo["category_counts"]["hook_guard_denials"] == 1
    assert ergo["category_counts"]["path_canary_latency"] == 1
    assert ergo["category_counts"]["lock_contention"] == 1
    assert ergo["category_counts"]["worktree_hygiene"] == 1
    assert len(ergo["bullets"]) >= 5

    degraded = synthesis["degraded_organs"]
    live_names = [item["organ"] for item in degraded["live"]]
    stale_names = [item["organ"] for item in degraded["stale"]]
    assert live_names == ["canary_probe"]
    assert set(stale_names) == {"legacy_indexer", "bus_dispatcher"}
    assert degraded["live"][0]["remediation_hint"]

    recs = synthesis["recommendations"]
    priorities = [r["priority"] for r in recs]
    assert "P0" in priorities
    assert "P1" in priorities
    assert "P2" in priorities

    draft = build_feedback_draft(
        tmp_path,
        answers={"summary": "Deep telemetry check"},
        depth="deep",
    )
    assert draft["verification"]["passed"] is True
    md = draft["markdown"]
    assert "## Deep Root-Cause & Telemetry Synthesis" in md
    assert "### Top Recurring Scar Families" in md
    assert "### CLI, Hook & Windows Ergonomics" in md
    assert "### Degraded Organs (Live vs Stale)" in md
    assert "### Prioritized High-ROI Recommendations" in md

    assert _synthetic_token() not in md
    assert _synthetic_win_path() not in md
    assert _synthetic_email() not in md


def test_deep_feedback_clean_empty_repo(tmp_path: Path) -> None:
    signals = collect_ops_signals(tmp_path, depth="deep")
    assert "deep_synthesis" in signals
    synthesis = signals["deep_synthesis"]
    assert synthesis["scar_families"] == []
    assert synthesis["recommendations"] == []

    md = render_deep_feedback_markdown(synthesis)
    assert "No active recurring scars detected" in md

    draft = build_feedback_draft(
        tmp_path,
        answers={"summary": "Clean repo"},
        depth="deep",
    )
    assert draft["verification"]["passed"] is True
    assert "No active recurring scars detected" in draft["markdown"]


def test_standard_depth_runs_deep_synthesis_by_default(tmp_path: Path) -> None:
    _seed_rich_ops_telemetry(tmp_path)

    signals = collect_ops_signals(tmp_path, depth="standard")
    assert "deep_synthesis" in signals
    synthesis = signals["deep_synthesis"]
    assert synthesis["total_scar_occurrences"] >= 1
    assert synthesis["scar_families"]

    draft = build_feedback_draft(
        tmp_path,
        answers={"summary": "Standard feedback"},
        depth="standard",
    )
    assert draft["verification"]["passed"] is True
    assert "## Deep Root-Cause & Telemetry Synthesis" in draft["markdown"]
    assert "### Top Recurring Scar Families" in draft["markdown"]


def test_synthesize_deep_feedback_ignores_forbidden_secret_files(tmp_path: Path) -> None:
    ops = tmp_path / ".ops" / "scars"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / ".env").write_text("SECRET_KEY=should_never_be_read\n", encoding="utf-8")
    (ops / "credentials.json").write_text('{"secret": "never"}', encoding="utf-8")

    synthesis = synthesize_deep_feedback(tmp_path)
    assert synthesis["scar_families"] == []
    assert synthesis["total_scar_occurrences"] == 0
