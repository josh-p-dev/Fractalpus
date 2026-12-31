"""Behavioral tests for sovereign harness telemetry and checksummed mission handoffs."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.sovereign.harness_telemetry import (
    NORMALIZED_TELEMETRY_SCHEMA_VERSION,
    HarnessTelemetryEvent,
    HarnessTelemetryLogger,
    canonicalize_harness_id,
    normalize_harness_telemetry_payload,
)
from fractalpus.sovereign.mission_handoff import (
    ChecksummedMissionHandoff,
    build_checksummed_handoff,
    check_cross_harness_equivalence,
    read_and_verify_handoff,
    validate_mission_status_contract,
    verify_handoff_checksum,
    write_handoff_packet,
)


def _synthetic_home_path() -> str:
    return "C:" + "\\Users\\synthetic_dev\\secret\\config.json"


def _write_mission(path: Path, payload: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_canonicalize_harness_id_aliases() -> None:
    assert canonicalize_harness_id("AG") == "antigravity"
    assert canonicalize_harness_id("codex") == "codex_cli"
    assert canonicalize_harness_id("Claude") == "claude_code"
    assert canonicalize_harness_id("  ") == "sovereign_standalone"


def test_normalize_all_four_harness_formats_and_deterministic_seal() -> None:
    ag_payload = {
        "substrate_id": "antigravity",
        "event_type": "dispatch_success",
        "latency_ms": 42.5,
        "ok": True,
        "reason": "completed",
        "metadata": {"step": 1},
    }
    rec_a = normalize_harness_telemetry_payload(ag_payload)
    rec_b = normalize_harness_telemetry_payload(ag_payload)
    assert rec_a.schema_version == NORMALIZED_TELEMETRY_SCHEMA_VERSION
    assert rec_a.source_format == "antigravity"
    assert rec_a.receipt_sha256 == rec_b.receipt_sha256
    assert len(rec_a.receipt_sha256) == 64

    codex_rec = normalize_harness_telemetry_payload(
        {
            "provider": "codex",
            "event": "completed",
            "duration_ms": 120.0,
            "exit_code": 0,
            "details": {"task": "verify"},
        }
    )
    assert codex_rec.source_format == "codex_cli"
    assert codex_rec.harness_id == "codex_cli"
    assert codex_rec.ok is True
    assert codex_rec.latency_ms == 120.0

    claude_rec = normalize_harness_telemetry_payload(
        {
            "client": "claude",
            "hook_event": "post_tool_use",
            "status": "ok",
            "duration_s": 0.25,
            "summary": "tool ok",
            "extra": {"tool": "pytest"},
        }
    )
    assert claude_rec.source_format == "claude_code"
    assert claude_rec.harness_id == "claude_code"
    assert claude_rec.latency_ms == 250.0
    assert claude_rec.ok is True

    parity_rec = normalize_harness_telemetry_payload(
        {
            "schema_version": "ParityReceiptV1",
            "verdict": "PASS",
            "passed": True,
            "total_blood_latency_ms": 15.0,
        }
    )
    assert parity_rec.source_format == "parity_gate"
    assert parity_rec.event_type == "parity_gate"
    assert parity_rec.ok is True


def test_secret_and_path_redaction_and_nan_negative_latency_safety(tmp_path: Path) -> None:
    log_path = tmp_path / "telemetry.jsonl"
    logger = HarnessTelemetryLogger(path=log_path)
    secret_val = "sk-" + "live-secret-token-1234567890"
    home_path = _synthetic_home_path()

    rec = logger.record_normalized_payload(
        {
            "substrate_id": "antigravity",
            "event_type": "dispatch_failure",
            "latency_ms": -42.0,
            "ok": False,
            "reason": f"failed reading {home_path} with {secret_val}",
            "metadata": {
                "api_key": secret_val,
                "nested": {"token": "tok_abc", "nan_val": float("nan"), "inf_val": float("inf")},
            },
        }
    )

    assert rec.latency_ms == 0.0
    assert secret_val not in rec.reason
    assert rec.metadata["api_key"] != secret_val
    assert rec.metadata["nested"]["token"] != "tok_abc"
    assert rec.metadata["nested"]["nan_val"] == 0.0
    assert rec.metadata["nested"]["inf_val"] == 0.0

    raw_text = log_path.read_text(encoding="utf-8")
    assert secret_val not in raw_text
    assert "tok_abc" not in raw_text
    assert "NaN" not in raw_text
    assert "Infinity" not in raw_text


def test_corrupt_jsonl_resilience_and_summarize_percentiles(tmp_path: Path) -> None:
    log_path = tmp_path / "events.jsonl"
    logger = HarnessTelemetryLogger(path=log_path)

    for latency in (10.0, 20.0, 30.0, 40.0, 100.0):
        logger.record(
            HarnessTelemetryEvent(
                event_type="dispatch_success",
                substrate_id="antigravity",
                timestamp_utc="2026-01-01T00:00:00+00:00",
                latency_ms=latency,
                ok=True,
                reason="ok",
            )
        )
    logger.record(
        HarnessTelemetryEvent(
            event_type="failover",
            substrate_id="codex_cli",
            timestamp_utc="2026-01-01T00:01:00+00:00",
            latency_ms=math.nan,
            ok=False,
            reason="timeout",
        )
    )
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write("{not-valid-json\n")
        fh.write("123\n")
        fh.write(json.dumps({"event_type": "invalid_type", "substrate_id": "x"}) + "\n")
        fh.write(
            json.dumps(
                {
                    "event_type": "probe",
                    "substrate_id": "antigravity",
                    "latency_ms": -5.0,
                    "ok": True,
                }
            )
            + "\n"
        )

    events = logger.read_events()
    assert len(events) == 7
    assert events[-1].latency_ms == 0.0

    summary = logger.summarize()
    assert summary["total_events"] == 7
    assert summary["failover_count"] == 1
    assert summary["p50_latency_ms"] == 20.0
    assert summary["p95_latency_ms"] >= 40.0
    assert 0.0 < summary["success_rate"] < 1.0


def test_handoff_checksum_tamper_detection_and_equivalence(tmp_path: Path) -> None:
    mission_file = _write_mission(
        tmp_path / ".ops" / "MISSION.json",
        {
            "project": "demo",
            "revision": 3,
            "goal_mode": True,
            "stop_condition": "all green",
            "status": "active",
            "scope_repo": "org/repo",
            "superseded_by": None,
        },
    )
    pkt_a = build_checksummed_handoff(
        tmp_path,
        source_substrate="antigravity",
        target_substrate="codex_cli",
        active_epic=100,
        active_issue=101,
        branch="feat/demo",
        owned_globs=("a.py",),
        context_digest="abc123",
        mission_path=mission_file,
    )
    pkt_b = build_checksummed_handoff(
        tmp_path,
        source_substrate="codex_cli",
        target_substrate="claude_code",
        active_epic=100,
        active_issue=101,
        branch="feat/demo",
        owned_globs=("a.py",),
        context_digest="abc123",
        mission_path=mission_file,
    )

    ok, reason = verify_handoff_checksum(pkt_a)
    assert ok is True
    assert reason == "ok"

    eq_ok, diffs = check_cross_harness_equivalence(pkt_a, pkt_b)
    assert eq_ok is True
    assert diffs == []

    handoff_path = write_handoff_packet(pkt_a, tmp_path / "handoff.json")
    loaded, loaded_ok, loaded_reason = read_and_verify_handoff(
        handoff_path,
        expected_scope_repo="org/repo",
        require_active_mission=True,
    )
    assert loaded_ok is True
    assert loaded_reason == "ok"
    assert loaded.sha256 == pkt_a.sha256

    tampered = ChecksummedMissionHandoff.from_dict({**pkt_a.to_dict(), "branch": "tampered"})
    tampered_ok, tampered_reason = verify_handoff_checksum(tampered)
    assert tampered_ok is False
    assert "mismatch" in tampered_reason


@pytest.mark.parametrize(
    ("contract", "expected_repo", "expected_ok", "fragment"),
    [
        (
            {"status": "active", "scope_repo": "org/repo", "superseded_by": None},
            "org/repo",
            True,
            "ok",
        ),
        (
            {"status": "completed", "scope_repo": "org/repo", "superseded_by": None},
            "org/repo",
            False,
            "expected 'active'",
        ),
        (
            {"status": "active", "scope_repo": "org/repo", "superseded_by": "m-next"},
            "org/repo",
            False,
            "superseded",
        ),
        (
            {"status": "active", "scope_repo": "other/repo", "superseded_by": None},
            "org/repo",
            False,
            "scope_repo mismatch",
        ),
        (None, "org/repo", False, "missing"),
    ],
)
def test_validate_mission_status_contract_fail_closed(
    contract: dict[str, object] | None,
    expected_repo: str,
    expected_ok: bool,
    fragment: str,
) -> None:
    ok, reason = validate_mission_status_contract(
        contract,
        expected_scope_repo=expected_repo,
    )
    assert ok is expected_ok
    assert fragment in reason
