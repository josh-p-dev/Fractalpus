"""End-to-end tests for the Canon Law 1 verification pipeline and studio CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import studio_cmd
from fractalpus.crucibles.canon_law1_e2e_pipeline import (
    SCHEMA_VERSION,
    CanonLaw1PipelineReceipt,
    CanonLaw1StageVerdict,
    format_canon_law1_summary,
    load_canon_law1_bundle,
    run_canon_law1_e2e_pipeline,
)
from fractalpus.crucibles.render_provenance_verifier import (
    HardwareInputEvent,
    build_render_provenance_bundle,
)

_SAMPLE_ARTIFACT_BYTES = b"canon-law1-pixel-audio-frame-0001"
_SAMPLE_TIMESTAMP = "2027-01-01T00:00:00+00:00"
_SAMPLE_PIXEL_HASH = "0x0123456789abcdef"


def _make_provenance_dict(
    *,
    artifact_bytes: bytes = _SAMPLE_ARTIFACT_BYTES,
    session_id: str = "sess-zw2-001",
    seat_id: str = "seat-desktop-2",
    source: str = "os_hardware",
    event_kind: str = "mouse_click",
    shortcut_tag: str = "",
    shortcut_tags: tuple[str, ...] = (),
) -> dict[str, Any]:
    event = HardwareInputEvent(
        seq=1,
        event_kind=event_kind,
        source=source,
        timestamp_utc=_SAMPLE_TIMESTAMP,
        payload_sha256=hashlib.sha256(b"click-save").hexdigest(),
        shortcut_tag=shortcut_tag,
    )
    bundle = build_render_provenance_bundle(
        artifact_id="art-zw2-001",
        media_kind="visual",
        seat_id=seat_id,
        session_id=session_id,
        events=(event,),
        artifact_bytes=artifact_bytes,
        created_utc=_SAMPLE_TIMESTAMP,
        shortcut_tags=shortcut_tags,
    )
    return bundle.to_dict()


def _make_element(
    *,
    element_id: str = "btn_save",
    role: str = "button",
    name: str = "Save",
    x: float = 10.0,
    y: float = 20.0,
    width: float = 100.0,
    height: float = 32.0,
    pixel_hash: str = _SAMPLE_PIXEL_HASH,
    age_ms: int = 20,
    frame_epoch: int = 1,
    occluded: bool = False,
) -> dict[str, Any]:
    return {
        "element_id": element_id,
        "role": role,
        "name": name,
        "bounds": {"x": x, "y": y, "width": width, "height": height},
        "pixel_hash": pixel_hash,
        "age_ms": age_ms,
        "frame_epoch": frame_epoch,
        "occluded": occluded,
    }


def _make_clean_bundle(
    *,
    run_id: str = "run-zw2-clean-001",
    artifact_bytes: bytes = _SAMPLE_ARTIFACT_BYTES,
    artifact_rel_path: str = ".ops/captures/out.bin",
) -> dict[str, Any]:
    digest = hashlib.sha256(artifact_bytes).hexdigest()
    return {
        "run_id": run_id,
        "provenance": _make_provenance_dict(artifact_bytes=artifact_bytes),
        "hardware": {
            "run_id": run_id,
            "action_traces": ["dispatch hardware click on desktop-2 target control"],
            "hardware_inputs": [
                {
                    "source": "sendinput",
                    "event_type": "mouse_click",
                    "target_desktop": "desktop-2",
                    "timestamp_utc": _SAMPLE_TIMESTAMP,
                }
            ],
            "artifacts": [
                {
                    "path": artifact_rel_path,
                    "kind": "visual",
                    "exists": True,
                    "size_bytes": len(artifact_bytes),
                    "is_tracked": False,
                    "sha256": digest,
                }
            ],
            "focus_events": [],
            "focus_theft_count": 0,
            "tracked_paths": [],
            "evidence_tier": "live_verified",
            "timestamp_utc": _SAMPLE_TIMESTAMP,
        },
        "uia_pixel_fusion": {
            "checks": [
                {
                    "expected": _make_element(age_ms=20),
                    "observed": _make_element(age_ms=25),
                }
            ]
        },
    }


def _write_bundle(tmp_path: Path, payload: Any, name: str = "bundle.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _build_studio_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    studio_cmd.register_parser(subparsers)
    return parser


def test_clean_bundle_passes_via_python_api(tmp_path: Path) -> None:
    bundle_dict = _make_clean_bundle()
    bundle_path = _write_bundle(tmp_path, bundle_dict)
    loaded = load_canon_law1_bundle(bundle_path)

    receipt = run_canon_law1_e2e_pipeline(
        loaded,
        repo_root=tmp_path,
        artifact_bytes=_SAMPLE_ARTIFACT_BYTES,
        expected_session_id="sess-zw2-001",
        expected_seat_id="seat-desktop-2",
    )

    assert SCHEMA_VERSION == "1.0"
    assert isinstance(receipt, CanonLaw1PipelineReceipt)
    assert receipt.schema_version == SCHEMA_VERSION
    assert receipt.run_id == "run-zw2-clean-001"
    assert receipt.passed is True
    assert receipt.verdict == "pass"
    assert receipt.honesty_tier == "live_verified"
    assert len(receipt.stages) == 3
    assert all(isinstance(stage, CanonLaw1StageVerdict) for stage in receipt.stages)
    assert all(stage.passed is True for stage in receipt.stages)
    assert not receipt.violation_reasons
    assert receipt.latency_ms >= 0.0
    assert receipt.timestamp_utc

    as_dict = receipt.to_dict()
    assert as_dict["schema_version"] == SCHEMA_VERSION
    assert as_dict["passed"] is True
    assert as_dict["verdict"] == "pass"
    assert len(as_dict["stages"]) == 3

    parsed_json = json.loads(receipt.to_json())
    assert {
        "schema_version",
        "run_id",
        "passed",
        "verdict",
        "honesty_tier",
        "stages",
        "violation_reasons",
        "latency_ms",
        "timestamp_utc",
    }.issubset(parsed_json)
    assert parsed_json["run_id"] == as_dict["run_id"]
    assert parsed_json["passed"] is True
    assert parsed_json["verdict"] == "pass"

    summary = format_canon_law1_summary(receipt)
    assert "pass" in summary.lower()
    assert receipt.run_id in summary


def test_clean_bundle_passes_via_studio_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle = _make_clean_bundle()
    bundle_path = _write_bundle(tmp_path, bundle)
    api_receipt = run_canon_law1_e2e_pipeline(bundle, repo_root=tmp_path)
    parser = _build_studio_parser()

    args_json = parser.parse_args(
        [
            "studio",
            "verify-canon-law1",
            "--bundle",
            str(bundle_path),
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    rc_json = studio_cmd.cmd_studio(args_json)
    out_json = capsys.readouterr().out
    assert rc_json == 0
    payload = json.loads(out_json)
    assert {
        "schema_version",
        "run_id",
        "passed",
        "verdict",
        "honesty_tier",
        "stages",
        "violation_reasons",
        "latency_ms",
        "timestamp_utc",
    }.issubset(payload)
    assert payload["run_id"] == api_receipt.run_id
    assert payload["passed"] is True
    assert payload["verdict"] == "pass"
    assert payload["honesty_tier"] == "unit_verified"

    args_alias = parser.parse_args(
        [
            "studio",
            "verify",
            "--bundle",
            str(bundle_path),
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    rc_alias = studio_cmd.cmd_studio(args_alias)
    out_alias = capsys.readouterr().out
    assert rc_alias == 0
    alias_payload = json.loads(out_alias)
    assert alias_payload["passed"] is True
    assert alias_payload["verdict"] == "pass"

    args_human = parser.parse_args(
        [
            "studio",
            "verify-canon-law1",
            "--bundle",
            str(bundle_path),
            "--repo-root",
            str(tmp_path),
        ]
    )
    rc_human = studio_cmd.cmd_studio(args_human)
    out_human = capsys.readouterr().out
    assert rc_human == 0
    assert "pass" in out_human.lower()
    assert len(out_human.strip().splitlines()) >= 2


def test_hollowing_bypass_trace_fails_closed_api_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle = _make_clean_bundle()
    bundle["hardware"]["action_traces"] = [
        "curl http://127.0.0.1:9999/internal/trigger"
    ]
    receipt = run_canon_law1_e2e_pipeline(bundle, repo_root=tmp_path)
    assert receipt.passed is False
    assert receipt.verdict != "pass"
    assert receipt.violation_reasons

    bundle_path = _write_bundle(tmp_path, bundle, name="hollowing.json")
    parser = _build_studio_parser()
    args = parser.parse_args(
        [
            "studio",
            "verify-canon-law1",
            "--bundle",
            str(bundle_path),
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    rc = studio_cmd.cmd_studio(args)
    out = capsys.readouterr().out
    assert rc == 1
    payload = json.loads(out)
    assert payload["passed"] is False
    assert payload["violation_reasons"]


def test_non_hardware_and_missing_input_attribution_fails_closed() -> None:
    # Missing hardware inputs in hardware stage
    missing_hw = _make_clean_bundle()
    missing_hw["hardware"]["hardware_inputs"] = []
    receipt_missing_hw = run_canon_law1_e2e_pipeline(missing_hw)
    assert receipt_missing_hw.passed is False
    assert receipt_missing_hw.violation_reasons

    # Forged / non-hardware input source in hardware stage
    forged_hw = _make_clean_bundle()
    forged_hw["hardware"]["hardware_inputs"] = [
        {
            "source": "scripted_inject",
            "event_type": "mouse_click",
            "target_desktop": "desktop-2",
            "timestamp_utc": _SAMPLE_TIMESTAMP,
        }
    ]
    receipt_forged_hw = run_canon_law1_e2e_pipeline(forged_hw)
    assert receipt_forged_hw.passed is False
    assert receipt_forged_hw.violation_reasons

    # Non-hardware source in provenance stage (even with valid recomputed hash chain)
    forged_prov = _make_clean_bundle()
    forged_prov["provenance"] = _make_provenance_dict(source="synthetic_api")
    receipt_forged_prov = run_canon_law1_e2e_pipeline(forged_prov)
    assert receipt_forged_prov.passed is False
    assert receipt_forged_prov.violation_reasons


def test_occluded_uia_pixel_fusion_target_fails_closed() -> None:
    bundle = _make_clean_bundle()
    bundle["uia_pixel_fusion"] = {
        "checks": [
            {
                "expected": _make_element(occluded=False),
                "observed": _make_element(occluded=True),
            }
        ]
    }
    receipt = run_canon_law1_e2e_pipeline(bundle)
    assert receipt.passed is False
    assert receipt.violation_reasons


def test_drifted_stale_and_elements_form_uia_pixel_fusion() -> None:
    # Position drift fails closed
    drifted = _make_clean_bundle()
    drifted["uia_pixel_fusion"] = {
        "checks": [
            {
                "expected": _make_element(x=10.0, y=20.0),
                "observed": _make_element(x=60.0, y=90.0),
            }
        ]
    }
    receipt_drifted = run_canon_law1_e2e_pipeline(drifted)
    assert receipt_drifted.passed is False
    assert receipt_drifted.violation_reasons

    # Stale frame / age_ms fails closed
    stale = _make_clean_bundle()
    stale["uia_pixel_fusion"] = {
        "checks": [
            {
                "expected": _make_element(age_ms=10, frame_epoch=1),
                "observed": _make_element(age_ms=5000, frame_epoch=2),
            }
        ]
    }
    receipt_stale = run_canon_law1_e2e_pipeline(stale)
    assert receipt_stale.passed is False
    assert receipt_stale.violation_reasons

    # expected_elements + observed_elements mapping form (aligned passes, mismatched fails)
    mapping_pass = _make_clean_bundle()
    mapping_pass["uia_pixel_fusion"] = {
        "expected_elements": {"btn_save": _make_element(element_id="btn_save")},
        "observed_elements": {"btn_save": _make_element(element_id="btn_save", age_ms=25)},
    }
    receipt_map_pass = run_canon_law1_e2e_pipeline(mapping_pass)
    assert receipt_map_pass.passed is True

    mapping_fail = _make_clean_bundle()
    mapping_fail["uia_pixel_fusion"] = {
        "expected_elements": {"btn_save": _make_element(element_id="btn_save")},
        "observed_elements": {
            "btn_save": _make_element(
                element_id="btn_save",
                pixel_hash="0xfedcba9876543210",
            )
        },
    }
    receipt_map_fail = run_canon_law1_e2e_pipeline(mapping_fail)
    assert receipt_map_fail.passed is False
    assert receipt_map_fail.violation_reasons

    # expected_elements + observed_elements list form (missing observed fails closed)
    list_missing = _make_clean_bundle()
    list_missing["uia_pixel_fusion"] = {
        "expected_elements": [_make_element(element_id="btn_save")],
        "observed_elements": [],
    }
    receipt_list_missing = run_canon_law1_e2e_pipeline(list_missing)
    assert receipt_list_missing.passed is False
    assert receipt_list_missing.violation_reasons


@pytest.mark.parametrize(
    "missing_key",
    ["provenance", "hardware", "uia_pixel_fusion"],
)
def test_missing_stage_evidence_fails_closed(missing_key: str) -> None:
    bundle = _make_clean_bundle()
    bundle.pop(missing_key)
    receipt = run_canon_law1_e2e_pipeline(bundle)
    assert receipt.passed is False
    assert receipt.violation_reasons


def test_empty_uia_pixel_fusion_fails_closed() -> None:
    bundle = _make_clean_bundle()
    bundle["uia_pixel_fusion"] = {}
    receipt = run_canon_law1_e2e_pipeline(bundle)
    assert receipt.passed is False
    assert receipt.violation_reasons


def test_missing_and_malformed_bundle_files_fail_closed_api_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = _build_studio_parser()
    missing_path = tmp_path / "does_not_exist.json"

    with pytest.raises((FileNotFoundError, OSError, ValueError)):
        load_canon_law1_bundle(missing_path)

    args_missing = parser.parse_args(
        ["studio", "verify-canon-law1", "--bundle", str(missing_path), "--json"]
    )
    assert studio_cmd.cmd_studio(args_missing) == 1
    capsys.readouterr()

    malformed_path = tmp_path / "malformed.json"
    malformed_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises((ValueError, json.JSONDecodeError)):
        load_canon_law1_bundle(malformed_path)

    args_malformed = parser.parse_args(
        ["studio", "verify-canon-law1", "--bundle", str(malformed_path), "--json"]
    )
    assert studio_cmd.cmd_studio(args_malformed) == 1
    capsys.readouterr()

    non_mapping_path = tmp_path / "list_bundle.json"
    non_mapping_path.write_text(json.dumps(["not", "a", "mapping"]), encoding="utf-8")
    with pytest.raises((TypeError, ValueError)):
        load_canon_law1_bundle(non_mapping_path)

    args_non_mapping = parser.parse_args(
        ["studio", "verify-canon-law1", "--bundle", str(non_mapping_path), "--json"]
    )
    assert studio_cmd.cmd_studio(args_non_mapping) == 1
    capsys.readouterr()


def test_tampered_provenance_bundle_fails_closed() -> None:
    # Broken trace hash chain
    broken_chain = _make_clean_bundle()
    broken_chain["provenance"]["trace_chain_sha256"] = "0" * 64
    receipt_chain = run_canon_law1_e2e_pipeline(broken_chain)
    assert receipt_chain.passed is False
    assert receipt_chain.violation_reasons

    # Tampered artifact bytes mismatch
    tampered_bytes = _make_clean_bundle()
    receipt_bytes = run_canon_law1_e2e_pipeline(
        tampered_bytes,
        artifact_bytes=b"tampered-payload-bytes",
    )
    assert receipt_bytes.passed is False
    assert receipt_bytes.violation_reasons

    # Banned shortcut tag
    shortcut_bundle = _make_clean_bundle()
    shortcut_bundle["provenance"] = _make_provenance_dict(shortcut_tag="cli_render")
    receipt_shortcut = run_canon_law1_e2e_pipeline(shortcut_bundle)
    assert receipt_shortcut.passed is False
    assert receipt_shortcut.violation_reasons


def test_existing_studio_subcommands_still_parse_cleanly() -> None:
    parser = _build_studio_parser()

    launch_args = parser.parse_args(
        ["studio", "launch", "--host", "127.0.0.1", "--port", "8765", "--no-browser"]
    )
    assert launch_args.studio_command == "launch"
    assert launch_args.port == 8765
    assert launch_args.no_browser is True

    inspect_args = parser.parse_args(["studio", "inspect", "--json"])
    assert inspect_args.studio_command == "inspect"
    assert inspect_args.json is True

    status_args = parser.parse_args(["studio", "status"])
    assert status_args.studio_command == "status"

    export_args = parser.parse_args(["studio", "export", "--output", "out.html"])
    assert export_args.studio_command == "export"
    assert export_args.output == "out.html"
