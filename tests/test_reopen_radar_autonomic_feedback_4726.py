"""Behavioral tests for autonomic Reopen Radar -> Epistemic Scar feedback loop (#4726)."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.reopen_radar.autonomic_feedback import (
    AutonomicFeedbackLoop,
    AutonomicFeedbackReport,
    CommandReceipt,
    EpistemicScarEmission,
    FrictionReceipt,
    WaveCompoundingMetrics,
    run_autonomic_feedback,
    scrub_private_text,
)
from fractalpus.reopen_radar.models import TriggerCondition
from fractalpus.reopen_radar.registry import ReopenRadarRegistry


def _snapshot_file(path: Path) -> tuple[bool, int | None, int | None]:
    if not path.exists():
        return (False, None, None)
    st = path.stat()
    return (True, st.st_mtime_ns, st.st_size)


def _init_real_git_repo(repo_root: Path) -> None:
    subprocess.run(
        ["git", "init"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@fractalpus.local"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Fractalpus Test"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    readme = repo_root / "README.md"
    readme.write_text("# Temp Repo\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )


def _make_receipt(
    *,
    wave_id: str,
    wave_index: int,
    fingerprint: str,
    symptom: str,
    command: str = "pytest tests/test_sample.py",
    exit_code: int = 1,
    stdout_excerpt: str = "",
    stderr_excerpt: str = "AssertionError: expected 200 got 500",
    evidence_path: str = ".ops/rsi/wave_receipt.json",
    latency_ms: float | None = None,
    tokens_used: int | None = None,
) -> FrictionReceipt:
    return FrictionReceipt(
        wave_id=wave_id,
        wave_index=wave_index,
        fingerprint=fingerprint,
        symptom=symptom,
        source_path=evidence_path,
        command_receipt=CommandReceipt(
            command=command,
            exit_code=exit_code,
            stdout_excerpt=stdout_excerpt,
            stderr_excerpt=stderr_excerpt,
            evidence_path=evidence_path,
        ),
        affected_globs=("fractalpus/reopen_radar/*.py",),
        tags=("reopen_radar", "autonomic"),
        latency_ms=latency_ms,
        tokens_used=tokens_used,
    )


def test_live_read_only_autonomic_feedback_against_real_repo() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    graveyard_path = repo_root / ".ops" / "graveyard.jsonl"
    radar_path = repo_root / ".ops" / "reopen_radar.jsonl"

    before_graveyard = _snapshot_file(graveyard_path)
    before_radar = _snapshot_file(radar_path)

    report = run_autonomic_feedback(repo_root, read_only=True)

    assert isinstance(report, AutonomicFeedbackReport)
    assert report.read_only is True
    assert report.mutated_files == ()
    assert report.compounding_metrics.compounding_trend in {
        "improving",
        "regressing",
        "flat",
        "insufficient_data",
    }

    serialized = json.dumps(report.to_dict(), sort_keys=True)
    round_tripped = AutonomicFeedbackReport.from_dict(json.loads(serialized))
    assert round_tripped.read_only is True
    assert round_tripped.mutated_files == ()
    assert round_tripped.compounding_metrics == report.compounding_metrics
    assert round_tripped.reopened_ids == report.reopened_ids
    assert round_tripped.emitted_scars == report.emitted_scars

    assert _snapshot_file(graveyard_path) == before_graveyard
    assert _snapshot_file(radar_path) == before_radar


def test_end_to_end_temp_git_repo_scars_dedup_and_compounding(tmp_path: Path) -> None:
    _init_real_git_repo(tmp_path)

    registry = ReopenRadarRegistry(repo_root=tmp_path)
    registry.register(
        hypothesis_id="hyp-blood-hook-fast",
        title="Enable blood hook inline gating",
        description="Reopen when native blood hook latency drops to <= 5.0ms",
        conditions=[
            TriggerCondition(
                metric_key="hook_latency_ms",
                operator="<=",
                threshold=5.0,
                unit="ms",
                description="Blood hook latency <= 5.0ms",
            )
        ],
        tags=("blood_hook", "latency"),
        affected_globs=("fractalpus/reopen_radar/*.py",),
        reason_deferred="Hook latency previously exceeded 5.0ms budget",
        proposed_wave_action="Re-enable inline blood hook gating",
    )

    shared_fp = "fp-hook-timeout-cluster"
    receipts = [
        _make_receipt(
            wave_id="wave-1",
            wave_index=1,
            fingerprint=shared_fp,
            symptom="Blood hook timed out during pre-commit validation",
            latency_ms=200.0,
            tokens_used=4000,
        ),
        _make_receipt(
            wave_id="wave-1",
            wave_index=1,
            fingerprint=shared_fp,
            symptom="Blood hook timed out during pre-commit validation",
            latency_ms=200.0,
            tokens_used=4000,
        ),
        _make_receipt(
            wave_id="wave-1",
            wave_index=1,
            fingerprint=shared_fp,
            symptom="Blood hook timed out during pre-commit validation",
            latency_ms=200.0,
            tokens_used=4000,
        ),
        _make_receipt(
            wave_id="wave-1",
            wave_index=1,
            fingerprint=shared_fp,
            symptom="Blood hook timed out during pre-commit validation",
            latency_ms=200.0,
            tokens_used=4000,
        ),
        _make_receipt(
            wave_id="wave-2",
            wave_index=2,
            fingerprint=shared_fp,
            symptom="Blood hook timed out during pre-commit validation",
            latency_ms=120.0,
            tokens_used=2500,
        ),
    ]

    wave_telemetry = {"blood_hook": {"latency_ms": 3.0}}

    first_report = run_autonomic_feedback(
        tmp_path,
        read_only=False,
        friction_receipts=receipts,
        wave_telemetry=wave_telemetry,
    )

    assert first_report.read_only is False
    assert first_report.new_scars_count >= 1
    assert len(first_report.emitted_scars) >= 1
    assert "hyp-blood-hook-fast" in first_report.reopened_ids

    now_dt = datetime.now(timezone.utc)
    for scar in first_report.emitted_scars:
        assert isinstance(scar, EpistemicScarEmission)
        assert scar.reason.strip() != ""
        expiry_dt = datetime.fromisoformat(scar.expiry_utc.replace("Z", "+00:00"))
        assert expiry_dt > now_dt
        assert scar.fingerprint.strip() != ""
        assert scar.scar_id.strip() != ""
        assert scar.command_receipt.command.strip() != ""
        assert isinstance(scar.command_receipt.exit_code, int)
        assert not isinstance(scar.command_receipt.exit_code, bool)
        assert len(scar.command_receipt.sha256) == 64

    graveyard_path = tmp_path / ".ops" / "graveyard.jsonl"
    assert graveyard_path.is_file()
    graveyard_lines_first = [
        line for line in graveyard_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(graveyard_lines_first) >= 1
    persisted_ids = {json.loads(line).get("scar_id") for line in graveyard_lines_first}
    for scar in first_report.emitted_scars:
        assert scar.scar_id in persisted_ids

    metrics = first_report.compounding_metrics
    assert isinstance(metrics, WaveCompoundingMetrics)
    assert metrics.waves_observed == 2
    assert metrics.recurring_friction_delta == -3
    assert metrics.friction_reduction_pct == pytest.approx(75.0)
    assert metrics.compounding_trend == "improving"
    assert metrics.latency_delta_ms is not None and metrics.latency_delta_ms < 0
    assert metrics.token_delta is not None and metrics.token_delta < 0
    assert metrics.resurrected_work_rate is not None and metrics.resurrected_work_rate > 0

    # Second run must be idempotent: zero new scars, deduplicated >= 1, graveyard unchanged
    second_report = run_autonomic_feedback(
        tmp_path,
        read_only=False,
        friction_receipts=receipts,
        wave_telemetry=wave_telemetry,
    )

    assert second_report.new_scars_count == 0
    assert second_report.deduplicated_scars_count >= 1
    assert second_report.compounding_metrics.scar_dedup_ratio == pytest.approx(1.0)

    graveyard_lines_second = [
        line for line in graveyard_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(graveyard_lines_second) == len(graveyard_lines_first)


def test_insufficient_data_honesty_for_empty_and_single_wave_repo(tmp_path: Path) -> None:
    _init_real_git_repo(tmp_path)

    empty_report = AutonomicFeedbackLoop(tmp_path).run(read_only=True)
    assert empty_report.compounding_metrics.compounding_trend == "insufficient_data"
    assert empty_report.compounding_metrics.recurring_friction_delta is None
    assert empty_report.compounding_metrics.friction_reduction_pct is None

    single_wave_receipts = [
        _make_receipt(
            wave_id="wave-only",
            wave_index=1,
            fingerprint="fp-single-wave",
            symptom="Single wave failure",
            latency_ms=100.0,
            tokens_used=1000,
        ),
        _make_receipt(
            wave_id="wave-only",
            wave_index=1,
            fingerprint="fp-single-wave",
            symptom="Single wave failure",
            latency_ms=100.0,
            tokens_used=1000,
        ),
    ]
    single_report = run_autonomic_feedback(
        tmp_path,
        read_only=True,
        friction_receipts=single_wave_receipts,
    )
    assert single_report.compounding_metrics.waves_observed == 1
    assert single_report.compounding_metrics.compounding_trend == "insufficient_data"
    assert single_report.compounding_metrics.recurring_friction_delta is None
    assert single_report.compounding_metrics.friction_reduction_pct is None


def test_fail_closed_validation_on_command_receipt_and_scar_emission() -> None:
    with pytest.raises(ValueError):
        CommandReceipt(command="", exit_code=1)

    with pytest.raises(ValueError):
        CommandReceipt(command="   ", exit_code=1)

    with pytest.raises((TypeError, ValueError)):
        CommandReceipt(command="pytest", exit_code=True)  # type: ignore[arg-type]

    with pytest.raises((TypeError, ValueError)):
        CommandReceipt(command="pytest", exit_code=False)  # type: ignore[arg-type]

    valid_receipt = CommandReceipt(command="pytest tests/test_x.py", exit_code=1)

    with pytest.raises(ValueError):
        EpistemicScarEmission(
            scar_id="scar-001",
            fingerprint="fp-001",
            symptom_pattern="recurring error",
            reason="",
            expiry_utc="2099-01-01T00:00:00Z",
            expiry_condition="TTL 30d",
            command_receipt=valid_receipt,
            source="tool_failure",
            severity="P1",
            affected_globs=("fractalpus/*.py",),
            tags=("test",),
            wave_id="wave-1",
            occurrence_count=2,
            deduplicated=False,
            persisted=False,
            provenance="unit_verified",
        )

    with pytest.raises(ValueError):
        EpistemicScarEmission(
            scar_id="scar-002",
            fingerprint="fp-002",
            symptom_pattern="recurring error",
            reason="Valid reason",
            expiry_utc="not-a-timestamp",
            expiry_condition="TTL 30d",
            command_receipt=valid_receipt,
            source="tool_failure",
            severity="P1",
            affected_globs=("fractalpus/*.py",),
            tags=("test",),
            wave_id="wave-1",
            occurrence_count=2,
            deduplicated=False,
            persisted=False,
            provenance="unit_verified",
        )

    with pytest.raises(ValueError):
        EpistemicScarEmission(
            scar_id="scar-003",
            fingerprint="fp-003",
            symptom_pattern="recurring error",
            reason="Valid reason",
            expiry_utc="",
            expiry_condition="TTL 30d",
            command_receipt=valid_receipt,
            source="tool_failure",
            severity="P1",
            affected_globs=("fractalpus/*.py",),
            tags=("test",),
            wave_id="wave-1",
            occurrence_count=2,
            deduplicated=False,
            persisted=False,
            provenance="unit_verified",
        )


def test_bucket_a_privacy_scrubbing_redacts_paths_and_secrets_before_scar_emission(
    tmp_path: Path,
) -> None:
    _init_real_git_repo(tmp_path)

    sensitive_samples = [
        r"C:\Users\alice\secret\file.py",
        "/Users/bob/proj/a.py",
        "/home/carol/app.py",
        "ghp_1234567890abcdef1234567890abcdef",
        "sk-secret1234567890abcdef",
        "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
    ]
    combined_text = " | ".join(sensitive_samples)
    scrubbed = scrub_private_text(combined_text)
    for raw in sensitive_samples:
        assert raw not in scrubbed
    assert "<REDACTED_USER_PATH>" in scrubbed
    assert "<REDACTED_SECRET>" in scrubbed

    receipts = [
        _make_receipt(
            wave_id="wave-1",
            wave_index=1,
            fingerprint="fp-privacy-leak",
            symptom=(
                r"Failed reading C:\Users\alice\secret\file.py and /Users/bob/proj/a.py "
                "with token ghp_1234567890abcdef1234567890abcdef"
            ),
            command="curl -H 'Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig' /home/carol/app.py",
            stdout_excerpt="key=sk-secret1234567890abcdef",
            stderr_excerpt=r"Traceback in C:\Users\alice\secret\file.py",
            evidence_path="/home/carol/app.py",
        ),
        _make_receipt(
            wave_id="wave-1",
            wave_index=1,
            fingerprint="fp-privacy-leak",
            symptom=(
                r"Failed reading C:\Users\alice\secret\file.py and /Users/bob/proj/a.py "
                "with token ghp_1234567890abcdef1234567890abcdef"
            ),
            command="curl -H 'Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig' /home/carol/app.py",
            stdout_excerpt="key=sk-secret1234567890abcdef",
            stderr_excerpt=r"Traceback in C:\Users\alice\secret\file.py",
            evidence_path="/home/carol/app.py",
        ),
    ]

    report = run_autonomic_feedback(
        tmp_path,
        read_only=False,
        friction_receipts=receipts,
    )
    assert len(report.emitted_scars) >= 1

    scar_payload = json.dumps([s.to_dict() for s in report.emitted_scars])
    for raw in sensitive_samples:
        assert raw not in scar_payload

    graveyard_path = tmp_path / ".ops" / "graveyard.jsonl"
    if graveyard_path.is_file():
        graveyard_text = graveyard_path.read_text(encoding="utf-8")
        for raw in sensitive_samples:
            assert raw not in graveyard_text
