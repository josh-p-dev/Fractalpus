"""Behavioral unit tests for GM-3 (#9145) wave verifier live dispatch."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from fractalpus.autopilot.artifact_retention_compactor import ArtifactRetentionPolicy
from fractalpus.ghost_hands.canon_law1_bypass_audit import (
    HardwareActionSample,
    audit_studio_workflow,
)
from fractalpus.vitals.wave_verifier_live_dispatch import (
    VerifierSpec,
    build_default_wave_verifier_registry,
    dispatch_wave_verifiers,
)


def _assert_utc_iso(ts: str) -> None:
    parsed = datetime.fromisoformat(ts)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() is not None
    assert parsed.utcoffset().total_seconds() == 0


def test_default_registry_invokes_all_four_verifiers_live(tmp_path: Path) -> None:
    retention_root = tmp_path / "artifacts"
    retention_root.mkdir()
    (retention_root / "old.log").write_text("log", encoding="utf-8")

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "state.txt").write_text("ok", encoding="utf-8")
    staging = tmp_path / "staging"
    staging.mkdir()

    out_path = tmp_path / "receipt.json"
    batch = dispatch_wave_verifiers(
        context={
            "issues": [],
            "sync_records": [],
            "repo_root_or_paths": (),
            "retention_root": retention_root,
            "retention_policy": ArtifactRetentionPolicy(dry_run=True),
            "workspaces": {"ws": workspace},
            "staging_root": staging,
            "snapshot_id": "gm3-snap-1",
            "actions": [{"action": "click", "backend": "pyautogui"}],
            "mega_epic_id": "9135",
            "epics": [],
        },
        output_path=out_path,
    )

    assert batch.total == 4
    assert batch.passed == 4
    assert batch.failed == 0
    assert batch.status == "ok"
    _assert_utc_iso(batch.timestamp_utc)
    for r in batch.receipts:
        assert r.status == "ok"
        assert r.error_type is None
        assert r.error_message is None
        _assert_utc_iso(r.timestamp_utc)

    assert out_path.exists()
    persisted = json.loads(out_path.read_text(encoding="utf-8"))
    assert persisted["status"] == "ok"
    assert persisted["total"] == 4


def test_selective_execution_by_group_and_name() -> None:
    by_group = dispatch_wave_verifiers(
        group="board_cells",
        context={"mega_epic_id": "9135", "epics": []},
    )
    assert [r.name for r in by_group.receipts] == ["portfolio_rollup_certifier"]
    assert by_group.passed == 1

    by_name = dispatch_wave_verifiers(
        names=("spec_code_drift",),
        context={"issues": [], "sync_records": [], "repo_root_or_paths": ()},
    )
    assert [r.name for r in by_name.receipts] == ["spec_code_drift"]
    assert by_name.passed == 1


def test_failure_isolation_reports_real_error_details() -> None:
    def _boom(_ctx):
        raise RuntimeError("synthetic failure for isolation test")

    def _ok(_ctx):
        return {"ok": True}

    batch = dispatch_wave_verifiers(
        registry=(
            VerifierSpec(name="failing", group="test", fn=_boom),
            VerifierSpec(name="passing", group="test", fn=_ok),
        )
    )

    assert batch.status == "partial"
    assert batch.total == 2
    assert batch.passed == 1
    assert batch.failed == 1
    fail_r = batch.receipts[0]
    assert fail_r.status == "error"
    assert fail_r.error_type == "RuntimeError"
    assert "synthetic failure" in (fail_r.error_message or "")
    _assert_utc_iso(fail_r.timestamp_utc)
    assert batch.receipts[1].status == "ok"


def test_canon_law1_audit_studio_workflow_invokes_latency_crucible() -> None:
    samples = [
        HardwareActionSample(
            sample_id="s1",
            os_name="windows",
            action="click",
            backend="pyautogui",
            latency_ms=10.0,
        )
    ]
    report = audit_studio_workflow(
        [{"action": "click", "backend": "pyautogui"}],
        latency_samples=samples,
    )
    rule_codes = {v.rule_code for v in report.verdicts}
    assert "OK_LATENCY_CRUCIBLE" in rule_codes or "LATENCY_CRUCIBLE_VIOLATION" in rule_codes


def test_default_registry_contains_unique_names() -> None:
    specs = build_default_wave_verifier_registry()
    names = [s.name for s in specs]
    assert len(names) == len(set(names))
    assert set(names) == {
        "spec_code_drift",
        "artifact_retention_dr",
        "canon_law1_bypass_and_latency",
        "portfolio_rollup_certifier",
    }


def test_vitals_package_reexport_dispatches_live_verifier_batch() -> None:
    from fractalpus import vitals

    assert vitals.WAVE_VERIFIER_DISPATCH_SCHEMA_VERSION == "gm3.wave_verifier_live_dispatch.v1"
    specs = vitals.build_default_wave_verifier_registry()
    assert len(specs) == 4
    batch = vitals.dispatch_wave_verifiers(
        names=("portfolio_rollup_certifier",),
        context={"mega_epic_id": "9135", "epics": []},
    )
    assert isinstance(batch, vitals.WaveVerifierBatchReceipt)
    assert batch.status == "ok"
    assert batch.passed == 1
    assert batch.failed == 0
    assert batch.receipts[0].name == "portfolio_rollup_certifier"
    _assert_utc_iso(batch.timestamp_utc)
