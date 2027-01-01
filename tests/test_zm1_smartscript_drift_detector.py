"""Behavioral tests for SmartScript drift detector and canary integration (ZM-1 #7817)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.smartscripts.canary import SmartScriptCanary, probe_runtime_drift
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    mint_patched_version,
)
from fractalpus.smartscripts.drift_detector import (
    DriftKind,
    DriftSeverity,
    detect_drift,
)


def _write_test_skill(
    store_dir: Path,
    skill_id: str,
    argv: list[str],
) -> tuple[Path, Path]:
    base_manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=skill_id.replace("-", "_"),
        version=1,
        steps=[
            SmartScriptStep(
                step_index=0,
                step_kind="shell",
                modality="cli",
                action="run_command",
                params={"argv": argv},
            )
        ],
    )
    _, script_path, manifest_path = mint_patched_version(
        base_manifest,
        base_manifest.steps,
        out_dir=store_dir,
        heal_reason="zm1_test_mint",
        heal_patch={},
    )
    return manifest_path, script_path


def test_clean_baseline_reports_no_drift() -> None:
    report = detect_drift(
        "clean-skill",
        expected_selectors={"submit": "#btn-submit", "name": "input[name='user']"},
        observed_selectors={"submit": "#btn-submit", "name": "input[name='user']"},
        expected_ui={"dialog": {"label": "Confirm", "role": "button", "bounds": [0, 0, 100, 40]}},
        observed_ui={"dialog": {"label": "Confirm", "role": "button", "bounds": [0, 0, 100, 40]}},
        expected_schema={"status": "ok", "count": 1, "active": True},
        observed_schema={"status": "ok", "count": 1, "active": True},
        dry_run_ok=True,
        integrity_ok=True,
        breaker_state="closed",
    )

    assert report.drifted is False
    assert report.primary_kind is DriftKind.NONE
    assert report.severity is DriftSeverity.INFO
    assert report.recommended_action == "none"
    assert report.findings == ()

    payload = json.loads(json.dumps(report.to_dict()))
    assert payload["drifted"] is False
    assert payload["primary_kind"] == "none"
    assert payload["severity"] == "info"
    assert payload["findings"] == []


def test_selector_drift_classifies_missing_and_changed_locators() -> None:
    report = detect_drift(
        "selector-skill",
        expected_selectors={"submit": "#btn-submit", "cancel": "#btn-cancel"},
        observed_selectors={"submit": "#btn-primary"},
    )

    assert report.drifted is True
    assert report.primary_kind is DriftKind.SELECTOR_DRIFT
    assert report.severity is DriftSeverity.CRITICAL
    assert report.recommended_action == "recompile"
    targets = {f.target for f in report.findings}
    assert "selector.submit" in targets
    assert "selector.cancel" in targets
    assert all(f.kind is DriftKind.SELECTOR_DRIFT for f in report.findings)


def test_ui_drift_classifies_changed_and_missing_elements() -> None:
    report = detect_drift(
        "ui-skill",
        expected_ui={
            "header": {"label": "Save", "role": "button", "bounds": [10, 20, 80, 30]},
            "footer": {"label": "Close", "role": "button"},
        },
        observed_ui={
            "header": {"label": "Save Changes", "role": "button", "bounds": [10, 20, 120, 30]},
        },
    )

    assert report.drifted is True
    assert report.primary_kind is DriftKind.UI_DRIFT
    assert report.severity is DriftSeverity.CRITICAL
    assert report.recommended_action == "recompile"
    by_target = {f.target: f for f in report.findings}
    assert by_target["ui.header.label"].severity is DriftSeverity.WARNING
    assert by_target["ui.header.bounds"].severity is DriftSeverity.WARNING
    assert by_target["ui.footer"].severity is DriftSeverity.CRITICAL


def test_schema_drift_classifies_missing_key_bool_vs_int_and_cli_errors() -> None:
    report = detect_drift(
        "schema-skill",
        expected_schema={"enabled": True, "retries": 3},
        observed_schema={"enabled": 1},
        schema_errors=["step[0]: unknown_fractalpus_subcommand: legacy-cmd"],
    )

    assert report.drifted is True
    assert report.primary_kind is DriftKind.SCHEMA_DRIFT
    assert report.severity is DriftSeverity.CRITICAL
    assert report.recommended_action == "recompile"
    messages = " ".join(f.message for f in report.findings)
    assert "type mismatch" in messages
    assert "missing required schema key" in messages
    assert "legacy-cmd" in messages


def test_multi_drift_precedence_and_json_serializability() -> None:
    report = detect_drift(
        "multi-drift-skill",
        expected_selectors={"ok": "#ok"},
        observed_selectors={"ok": "#different"},
        expected_ui={"panel": {"label": "Home"}},
        observed_ui={"panel": {"label": "Dashboard"}},
        expected_schema={"count": 1},
        observed_schema={"count": "one"},
        integrity_ok=False,
        integrity_error="sha256 mismatch",
        breaker_state="open",
        dry_run_ok=False,
        dry_run_error="render error",
    )

    assert report.drifted is True
    assert report.primary_kind is DriftKind.INTEGRITY_DRIFT
    assert report.severity is DriftSeverity.CRITICAL
    kinds_present = {f.kind for f in report.findings}
    assert DriftKind.INTEGRITY_DRIFT in kinds_present
    assert DriftKind.SCHEMA_DRIFT in kinds_present
    assert DriftKind.SELECTOR_DRIFT in kinds_present
    assert DriftKind.UI_DRIFT in kinds_present
    assert DriftKind.RUNTIME_DRIFT in kinds_present

    roundtrip = json.loads(json.dumps(report.to_dict()))
    assert roundtrip["primary_kind"] == "integrity_drift"
    assert roundtrip["severity"] == "critical"
    assert len(roundtrip["findings"]) == len(report.findings)

    # Without integrity drift, schema drift takes precedence over selector/UI/runtime.
    no_integrity = detect_drift(
        "schema-wins-skill",
        expected_selectors={"ok": "#ok"},
        observed_selectors={},
        expected_ui={"panel": {"label": "Home"}},
        observed_ui={},
        schema_errors=["missing flag"],
        breaker_state="open",
    )
    assert no_integrity.primary_kind is DriftKind.SCHEMA_DRIFT


def test_probe_runtime_drift_attaches_drift_report() -> None:
    clean = probe_runtime_drift("healthy-runtime-skill")
    assert clean.drifted is False
    assert clean.details["drift_report"]["primary_kind"] == "none"
    assert clean.details["drift_report"]["drifted"] is False

    open_cb = probe_runtime_drift("open-cb-skill", breaker_state="open")
    assert open_cb.drifted is True
    assert open_cb.drift_kind == "circuit_open"
    assert open_cb.details["drift_report"]["primary_kind"] == "runtime_drift"
    assert open_cb.details["drift_report"]["severity"] == "warning"

    bad_schema = probe_runtime_drift(
        "schema-err-skill",
        cli_schema_ok=False,
        error="unknown subcommand",
    )
    assert bad_schema.drifted is True
    assert bad_schema.drift_kind == "cli_schema_drift"
    assert bad_schema.details["drift_report"]["primary_kind"] == "schema_drift"
    assert bad_schema.details["drift_report"]["severity"] == "critical"


def test_canary_probe_skill_drift_healthy_schema_and_integrity(tmp_path: Path) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    canary = SmartScriptCanary(repo_root=tmp_path, store_dir=store_dir)
    known_cmds = {"status", "doctor"}

    # Healthy manifest reports drifted=False with clean drift_report.
    _write_test_skill(store_dir, "healthy-skill", ["fractalpus", "status"])
    healthy_receipt = canary.probe_skill_drift(
        "healthy-skill",
        emit_receipt=False,
        known_subcommands=known_cmds,
    )
    assert healthy_receipt.drifted is False
    assert healthy_receipt.details["drift_report"]["primary_kind"] == "none"
    assert healthy_receipt.details["drift_report"]["drifted"] is False

    # Drifted CLI subcommand reports SCHEMA_DRIFT.
    _write_test_skill(store_dir, "drifted-cli-skill", ["fractalpus", "removed-subcmd"])
    schema_receipt = canary.probe_skill_drift(
        "drifted-cli-skill",
        emit_receipt=False,
        known_subcommands=known_cmds,
    )
    assert schema_receipt.drifted is True
    assert schema_receipt.drift_kind == "cli_schema_drift"
    assert schema_receipt.details["drift_report"]["primary_kind"] == "schema_drift"
    assert schema_receipt.details["drift_report"]["severity"] == "critical"

    # Tampered script file reports INTEGRITY_DRIFT.
    _, script_path = _write_test_skill(store_dir, "tampered-skill", ["fractalpus", "status"])
    script_path.write_text("#!/usr/bin/env python3\nprint('tampered')\n", encoding="utf-8")
    integrity_receipt = canary.probe_skill_drift(
        "tampered-skill",
        emit_receipt=False,
        known_subcommands=known_cmds,
    )
    assert integrity_receipt.drifted is True
    assert integrity_receipt.drift_kind == "integrity_failure"
    assert integrity_receipt.details["drift_report"]["primary_kind"] == "integrity_drift"
    assert integrity_receipt.details["drift_report"]["severity"] == "critical"
