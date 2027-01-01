"""Behavioral and adversarial tests for FH-3 #8949 retention & redaction enforcer."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from fractalpus.security.egress_redactor import EgressRedactionResult
from fractalpus.telemetry_cells import (
    redacted_support_bundle,
    retention_redaction_enforcer,
)
from fractalpus.telemetry_cells.redacted_support_bundle import (
    scan_bundle_text_for_leaks,
)
from fractalpus.telemetry_cells.retention_redaction_enforcer import (
    RetentionComplianceReceipt,
    RetentionLeakError,
    RetentionPolicy,
    WorkspaceRetentionReport,
    enforce_telemetry_retention_and_redaction,
)


def _synth_host_path() -> str:
    """Build a synthetic Windows-style host path via concatenation (Bucket-A safe)."""
    return "C" + ":" + "\\Us" + "ers\\" + "alice_demo" + "\\proj\\telemetry.log"


def _synth_email() -> str:
    """Build a synthetic email address via concatenation (Bucket-A safe)."""
    return "alice.demo" + "@" + "example" + ".org"


def _synth_secret() -> str:
    """Build a synthetic credential token via concatenation (Bucket-A safe)."""
    return "gh" + "p_" + ("A1b2C3d4" * 5)


def _set_mtime(path: Path, epoch: float) -> None:
    os.utime(path, (epoch, epoch))


def test_reexport_integration_via_redacted_support_bundle() -> None:
    """All public FH-3 symbols are re-exported from redacted_support_bundle."""
    assert redacted_support_bundle.RetentionComplianceReceipt is RetentionComplianceReceipt
    assert redacted_support_bundle.RetentionLeakError is RetentionLeakError
    assert redacted_support_bundle.RetentionPolicy is RetentionPolicy
    assert redacted_support_bundle.WorkspaceRetentionReport is WorkspaceRetentionReport
    assert (
        redacted_support_bundle.enforce_telemetry_retention_and_redaction
        is enforce_telemetry_retention_and_redaction
    )
    for name in (
        "RetentionComplianceReceipt",
        "RetentionLeakError",
        "RetentionPolicy",
        "WorkspaceRetentionReport",
        "enforce_telemetry_retention_and_redaction",
    ):
        assert name in redacted_support_bundle.__all__
        assert name in retention_redaction_enforcer.__all__


def test_negative_ttl_rejected() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        RetentionPolicy(ttl_seconds=-1.0)


def test_multi_workspace_ttl_pruning_exact_counts_and_reclaimed_bytes(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    ttl = 3600.0

    ws_alpha = tmp_path / "ws_alpha"
    ws_beta = tmp_path / "ws_beta"
    ws_missing = tmp_path / "ws_missing"
    ws_alpha.mkdir()
    ws_beta.mkdir()

    alpha_old = ws_alpha / "old_a.log"
    alpha_old_bytes = b"expired alpha telemetry payload\n"
    alpha_old.write_bytes(alpha_old_bytes)
    _set_mtime(alpha_old, now - ttl - 10.0)

    alpha_fresh = ws_alpha / "fresh_a.log"
    alpha_fresh.write_bytes(b"status=ok\n")
    _set_mtime(alpha_fresh, now - 60.0)

    beta_old_1 = ws_beta / "old_b1.jsonl"
    beta_old_1_bytes = b'{"event":"old1"}\n'
    beta_old_1.write_bytes(beta_old_1_bytes)
    _set_mtime(beta_old_1, now - ttl - 500.0)

    beta_old_2 = ws_beta / "old_b2.txt"
    beta_old_2_bytes = b"expired beta two"
    beta_old_2.write_bytes(beta_old_2_bytes)
    _set_mtime(beta_old_2, now - ttl - 1.0)

    beta_fresh = ws_beta / "fresh_b.json"
    beta_fresh.write_bytes(b'{"status":"clean"}\n')
    _set_mtime(beta_fresh, now - ttl)  # exactly at TTL boundary: keep

    receipt = enforce_telemetry_retention_and_redaction(
        {"alpha": ws_alpha, "beta": ws_beta, "missing": ws_missing},
        RetentionPolicy(ttl_seconds=ttl),
        now_epoch=now,
    )

    assert receipt.workspaces_scanned == 3
    assert receipt.files_scanned == 5
    assert receipt.expired_files_pruned == 3
    expected_reclaimed = len(alpha_old_bytes) + len(beta_old_1_bytes) + len(beta_old_2_bytes)
    assert receipt.reclaimed_bytes == expected_reclaimed
    assert receipt.files_redacted == 0
    assert receipt.redaction_hits == 0
    assert receipt.leak_violations == 0
    assert receipt.compliant is True

    assert not alpha_old.exists()
    assert not beta_old_1.exists()
    assert not beta_old_2.exists()
    assert alpha_fresh.exists()
    assert beta_fresh.exists()

    by_id = {report.workspace_id: report for report in receipt.per_workspace}
    assert by_id["alpha"].expired_files_pruned == 1
    assert by_id["alpha"].reclaimed_bytes == len(alpha_old_bytes)
    assert by_id["beta"].expired_files_pruned == 2
    assert by_id["beta"].reclaimed_bytes == len(beta_old_1_bytes) + len(beta_old_2_bytes)
    assert by_id["missing"].files_scanned == 0
    assert by_id["missing"].compliant is True


def test_clean_active_telemetry_passes_compliant(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    ws = tmp_path / "clean_ws"
    ws.mkdir()

    log_file = ws / "run.log"
    log_file.write_text("phase=verify status=green count=42\n", encoding="utf-8")
    _set_mtime(log_file, now - 10.0)

    json_file = ws / "summary.json"
    json_file.write_text('{"ok": true, "items": 3}\n', encoding="utf-8")
    _set_mtime(json_file, now - 5.0)

    receipt = enforce_telemetry_retention_and_redaction(
        [ws],
        RetentionPolicy(ttl_seconds=3600.0),
        now_epoch=now,
    )

    assert receipt.compliant is True
    assert receipt.workspaces_scanned == 1
    assert receipt.files_scanned == 2
    assert receipt.expired_files_pruned == 0
    assert receipt.reclaimed_bytes == 0
    assert receipt.files_redacted == 0
    assert receipt.redaction_hits == 0
    assert receipt.leak_violations == 0
    assert receipt.per_workspace[0].workspace_id == "clean_ws"


def test_synthetic_payloads_redacted_in_place_and_verified_clean(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    ws = tmp_path / "dirty_ws"
    ws.mkdir()

    host_path = _synth_host_path()
    email = _synth_email()
    secret = _synth_secret()

    telemetry = ws / "session.log"
    telemetry.write_text(
        f"path={host_path}\nowner={email}\ntoken={secret}\n",
        encoding="utf-8",
    )
    _set_mtime(telemetry, now - 30.0)

    # Non-matching extension and invalid UTF-8 binary file should be ignored safely.
    ignored_ext = ws / "archive.bin"
    ignored_ext.write_bytes(b"\xff\xfe\x00\x01")
    _set_mtime(ignored_ext, now - 30.0)

    receipt = enforce_telemetry_retention_and_redaction(
        {"dirty": ws},
        RetentionPolicy(ttl_seconds=3600.0, redact_in_place=True, fail_closed_on_leak=True),
        now_epoch=now,
    )

    assert receipt.compliant is True
    assert receipt.files_redacted == 1
    assert receipt.redaction_hits >= 3
    assert receipt.leak_violations == 0

    scrubbed = telemetry.read_text(encoding="utf-8")
    assert host_path not in scrubbed
    assert email not in scrubbed
    assert secret not in scrubbed
    assert scan_bundle_text_for_leaks(scrubbed) == []
    assert ignored_ext.read_bytes() == b"\xff\xfe\x00\x01"


def test_fail_closed_leak_error_never_echoes_raw_secrets(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    ws = tmp_path / "leak_ws"
    ws.mkdir()

    host_path = _synth_host_path()
    email = _synth_email()
    secret = _synth_secret()

    telemetry = ws / "leaked.log"
    telemetry.write_text(
        f"path={host_path}\nowner={email}\ntoken={secret}\n",
        encoding="utf-8",
    )
    _set_mtime(telemetry, now - 5.0)

    receipt_path = tmp_path / "receipts" / "leak_receipt.json"

    def _bypass_redactor(text: str) -> EgressRedactionResult:
        return EgressRedactionResult(
            redacted_text=text,
            clean=True,
            hits=[],
            fail_closed_triggered=False,
        )

    with pytest.raises(RetentionLeakError) as exc_info:
        enforce_telemetry_retention_and_redaction(
            {"leak_ws": ws},
            RetentionPolicy(
                ttl_seconds=3600.0,
                redact_in_place=True,
                fail_closed_on_leak=True,
                receipt_path=receipt_path,
            ),
            now_epoch=now,
            redactor=_bypass_redactor,
        )

    err_msg = str(exc_info.value)
    assert "telemetry_retention_leak_detected" in err_msg
    assert secret not in err_msg
    assert email not in err_msg
    assert host_path not in err_msg

    assert receipt_path.is_file()
    raw_receipt = receipt_path.read_text(encoding="utf-8")
    assert secret not in raw_receipt
    assert email not in raw_receipt
    assert host_path not in raw_receipt

    parsed = json.loads(raw_receipt)
    assert parsed["compliant"] is False
    assert parsed["leak_violations"] > 0
    assert parsed["per_workspace"][0]["compliant"] is False
    assert len(parsed["per_workspace"][0]["violation_rules"]) > 0


def test_atomic_receipt_path_output_verification(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    ws = tmp_path / "ws"
    ws.mkdir()

    active = ws / "metrics.jsonl"
    active.write_text('{"latency_ms": 12}\n', encoding="utf-8")
    _set_mtime(active, now - 15.0)

    receipt_dir = tmp_path / "nested" / "receipts"
    receipt_path = receipt_dir / "compliance.json"

    receipt = enforce_telemetry_retention_and_redaction(
        {"ws": ws},
        RetentionPolicy(ttl_seconds=3600.0, receipt_path=receipt_path),
        now_epoch=now,
    )

    assert receipt_path.is_file()
    raw_bytes = receipt_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")

    payload = json.loads(raw_bytes.decode("utf-8"))
    assert payload == receipt.to_dict()
    assert payload["schema_version"] == "1.0"
    assert payload["compliant"] is True
    assert payload["enforced_at_utc"]

    # No leftover temporary files from atomic write.
    leftover = [p.name for p in receipt_dir.iterdir()]
    assert leftover == ["compliance.json"]
