"""Behavioral tests for intent-drift recovery scoring and MCP parity."""

from __future__ import annotations

import json
import time
from pathlib import Path

from fractalpus.recover_intent.mcp_parity import (
    REQUIRED_WAVE4_ORGANS,
    build_intent_drift_mcp_payload,
    verify_intent_drift_mcp_parity,
    verify_wave4_mcp_parity,
)
from fractalpus.recover_intent.session_trigger import (
    DriftReportV1,
    score_intent_drift,
)


def test_aligned_vs_drifted_vs_missing_targets(tmp_path: Path) -> None:
    target = tmp_path / "src" / "alpha.py"
    target.parent.mkdir(parents=True)
    target.write_text("def drift_scoring_engine():\n    return 'aligned'\n", encoding="utf-8")

    report = score_intent_drift(
        tmp_path,
        intent_items=[
            {
                "goal_id": "g-aligned",
                "statement": "Implement drift scoring engine",
                "paths": ["src/alpha.py"],
                "status": "active",
            },
            {
                "goal_id": "g-drifted",
                "statement": "Refactor quantum telemetry pipeline",
                "paths": ["src/alpha.py"],
                "status": "active",
            },
            {
                "goal_id": "g-missing",
                "statement": "Maintain legacy module",
                "paths": ["src/does_not_exist.py"],
                "status": "active",
            },
        ],
    )
    assert isinstance(report, DriftReportV1)
    assert report.ok is True
    assert report.goals_evaluated == 3
    by_id = {f.goal_id: f for f in report.findings}
    assert by_id["g-aligned"].status == "aligned"
    assert by_id["g-aligned"].score <= 0.25
    assert by_id["g-drifted"].status == "drifted"
    assert by_id["g-drifted"].score > 0.5
    assert by_id["g-missing"].status == "missing_target"
    assert by_id["g-missing"].score == 1.0


def test_stale_goal_surfacing_from_mission_and_explicit_items(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    mission = {
        "status": "superseded",
        "superseded_by": "mission-v2",
        "mission": "Old mission targeting missing file",
        "target_paths": ["missing/path.py"],
        "updated_at": "2020-01-01T00:00:00Z",
    }
    (ops_dir / "MISSION.json").write_text(json.dumps(mission), encoding="utf-8")

    now_epoch = time.time()
    report = score_intent_drift(
        tmp_path,
        stale_after_days=30.0,
        now_epoch=now_epoch,
    )
    reasons = {g.reason for g in report.stale_goals}
    assert "superseded" in reasons
    assert "missing_path" in reasons
    assert "aged" in reasons


def test_bounded_disk_reads_truncate_large_files_and_limit_count(tmp_path: Path) -> None:
    f1 = tmp_path / "f1.txt"
    f2 = tmp_path / "f2.txt"
    f1.write_text("alpha " * 500, encoding="utf-8")
    f2.write_text("beta " * 500, encoding="utf-8")

    report = score_intent_drift(
        tmp_path,
        intent_items=[
            {
                "goal_id": "g1",
                "statement": "alpha beta",
                "paths": ["f1.txt", "f2.txt"],
            }
        ],
        max_files=1,
        max_bytes_per_file=64,
    )
    assert report.files_scanned == 1
    assert report.bytes_read <= 64
    assert report.truncated_files == 1


def test_strict_redaction_of_local_paths_and_secrets(tmp_path: Path) -> None:
    win_path = "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "secret.env"
    mac_path = "/" + "Users" + "/" + "alice" + "/project/key.pem"
    linux_path = "/" + "home" + "/" + "bob" + "/.config/token"
    fake_sk = "sk-" + "abcdefghijkl123456"
    fake_bearer = "Bearer " + "eyJhbGciOiJIUzI1NiJ9.payload"

    report = score_intent_drift(
        tmp_path,
        intent_items=[
            {
                "goal_id": "g-redact",
                "statement": f"Read {win_path} and {mac_path} and {linux_path} with {fake_sk} {fake_bearer}",
                "status": "superseded",
                "superseded_by": "g-new",
            }
        ],
    )
    serialized = json.dumps(report.to_dict())
    assert win_path not in serialized
    assert mac_path not in serialized
    assert linux_path not in serialized
    assert fake_sk not in serialized
    assert "eyJhbGciOiJIUzI1NiJ9" not in serialized
    assert "<LOCAL_PATH>" in serialized
    assert "<REDACTED_SECRET>" in serialized


def test_mcp_parity_payload_and_wave4_contract(tmp_path: Path) -> None:
    f = tmp_path / "mod.py"
    f.write_text("def verify_parity():\n    return True\n", encoding="utf-8")

    wave4 = verify_wave4_mcp_parity()
    assert wave4["schema_version"] == "Wave4McpParityReceiptV1"
    assert wave4["required_organs"] == list(REQUIRED_WAVE4_ORGANS)

    payload = build_intent_drift_mcp_payload(
        tmp_path,
        intent_items=[
            {
                "goal_id": "g-mcp",
                "statement": "Verify parity helper",
                "paths": ["mod.py"],
            }
        ],
    )
    assert payload["schema_version"] == "IntentDriftMcpPayloadV1"
    assert payload["ok"] is True
    assert payload["goals_evaluated"] == 1
    assert payload["aligned_count"] == 1

    receipt = verify_intent_drift_mcp_parity(
        tmp_path,
        intent_items=[
            {
                "goal_id": "g-mcp",
                "statement": "Verify parity helper",
                "paths": ["mod.py"],
            }
        ],
    )
    assert receipt["schema_version"] == "IntentDriftMcpParityReceiptV1"
    assert receipt["drift_parity_ok"] is True
