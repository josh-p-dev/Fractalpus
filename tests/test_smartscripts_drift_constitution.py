"""Behavioral tests for CB-3 (#5997): SmartScripts drift-recompiler & constitution-kernel fail-closed hardening."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
    generate_script_source,
)
from fractalpus.smartscripts.constitution_kernel import (
    DEFAULT_MANIFEST_REL,
    DEPOT_AVAILABLE,
    ConstitutionError,
    ConstitutionReviewSmartScript,
    run_constitution_evolve,
    run_constitution_review,
    scan_artifact_findings,
)
from fractalpus.smartscripts.drift_recompiler import (
    DEFAULT_COMPILER_ABI,
    DRIFT_SCHEMA_OR_SHA_DRIFT,
    PROVENANCE_SYNTHETIC,
    detect_pack_drift,
    shadow_verify_candidate,
    synthesize_candidate_pack,
)


def _write_valid_pack(store_dir: Path, skill_id: str, *, active_overrides: dict[str, Any] | None = None) -> Path:
    pack_dir = store_dir / skill_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="noop",
        params={"argv": [sys.executable, "-c", "pass"]},
        expected_exit_code=0,
        timeout_s=15.0,
    )
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=f"workflow-{skill_id}",
        version=1,
        schema_version="2.1",
        manifest_schema_version="2.1",
        compiler_abi=DEFAULT_COMPILER_ABI,
        steps=[step],
        provenance=PROVENANCE_SYNTHETIC,
        script_filename="v1.py",
        degraded=False,
        enabled=True,
    )
    source = generate_script_source(manifest, store_dir=store_dir)
    (pack_dir / "v1.py").write_text(source, encoding="utf-8")
    manifest.script_sha256 = _sha256_hex(source)
    manifest.manifest_sha256 = manifest.compute_sha256()
    (pack_dir / "v1.manifest.json").write_text(
        json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    active_payload: dict[str, Any] = {
        "skill_id": skill_id,
        "active_version": 1,
        "versions": [1],
        "script_sha256": manifest.script_sha256,
        "manifest_sha256": manifest.manifest_sha256,
        "health_state": "healthy",
        "skill_status": "active",
        "status": "active",
        "degraded": False,
    }
    if active_overrides:
        active_payload.update(active_overrides)
    (pack_dir / "active.json").write_text(
        json.dumps(active_payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return pack_dir


def test_detect_pack_drift_rejects_malformed_active_version_type(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    pack_dir = _write_valid_pack(store_dir, "bad-ver-type", active_overrides={"active_version": "1"})

    report = detect_pack_drift(pack_dir, repo_root=tmp_path)
    assert report.drifted is True
    assert DRIFT_SCHEMA_OR_SHA_DRIFT in report.drift_kinds
    assert any("active_version must be an int" in f.detail for f in report.findings)


def test_detect_pack_drift_rejects_bool_active_version(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    pack_dir = _write_valid_pack(store_dir, "bool-ver-type", active_overrides={"active_version": True})

    report = detect_pack_drift(pack_dir, repo_root=tmp_path)
    assert report.drifted is True
    assert DRIFT_SCHEMA_OR_SHA_DRIFT in report.drift_kinds
    assert any("active_version must be an int" in f.detail for f in report.findings)


@pytest.mark.parametrize("bad_sha", ["", "   ", None, 12345])
def test_detect_pack_drift_rejects_empty_or_non_string_active_sha(tmp_path: Path, bad_sha: Any) -> None:
    store_dir = tmp_path / "smartscripts"
    pack_dir = _write_valid_pack(store_dir, "bad-sha", active_overrides={"script_sha256": bad_sha})

    report = detect_pack_drift(pack_dir, repo_root=tmp_path)
    assert report.drifted is True
    assert DRIFT_SCHEMA_OR_SHA_DRIFT in report.drift_kinds
    assert any("script_sha256 is empty or non-string" in f.detail for f in report.findings)


def test_detect_pack_drift_rejects_non_dict_active_json(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    pack_dir = _write_valid_pack(store_dir, "list-active")
    (pack_dir / "active.json").write_text("[1, 2, 3]\n", encoding="utf-8")

    report = detect_pack_drift(pack_dir, repo_root=tmp_path)
    assert report.drifted is True
    assert DRIFT_SCHEMA_OR_SHA_DRIFT in report.drift_kinds
    assert any("expected JSON object" in f.detail for f in report.findings)


def test_detect_pack_drift_rejects_non_dict_manifest(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    pack_dir = _write_valid_pack(store_dir, "list-manifest")
    (pack_dir / "v1.manifest.json").write_text('["not-a-dict"]\n', encoding="utf-8")

    report = detect_pack_drift(pack_dir, repo_root=tmp_path)
    assert report.drifted is True
    assert DRIFT_SCHEMA_OR_SHA_DRIFT in report.drift_kinds
    assert any("expected JSON object" in f.detail for f in report.findings)


def test_shadow_verify_candidate_fails_closed_on_unexpected_contract_return(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    pack_dir = _write_valid_pack(store_dir, "unexpected-contract")
    stage_dir = tmp_path / "stage"
    candidate = synthesize_candidate_pack(
        pack_dir,
        staging_dir=stage_dir,
        store_dir=store_dir,
        provenance=PROVENANCE_SYNTHETIC,
    )

    result = shadow_verify_candidate(
        candidate,
        contract_runner=lambda _cand: "unexpected-string",
    )
    assert result.passed is False
    assert any("unexpected_contract_runner_return_type: str" in m for m in result.mismatches)


def test_scan_artifact_findings_catches_quoted_mock_tautology() -> None:
    code = (
        "def test_example():\n"
        "    mock_client.return_value = 'ok'\n"
        "    assert mock_client() == 'ok'\n"
    )
    findings = scan_artifact_findings(code, file_label="sample_test.py")
    assert any(f.get("mode") == "mock_tautology_test" for f in findings)


@pytest.mark.skipif(not DEPOT_AVAILABLE, reason="smartscript-depot not installed")
def test_run_constitution_review_rejects_non_str_content(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="content must be a str"):
        run_constitution_review(None, repo_root=tmp_path)  # type: ignore[arg-type]


@pytest.mark.skipif(not DEPOT_AVAILABLE, reason="smartscript-depot not installed")
def test_run_constitution_evolve_rejects_malformed_substrate_manifest(tmp_path: Path) -> None:
    manifest_path = tmp_path / DEFAULT_MANIFEST_REL
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text("{not-valid-json", encoding="utf-8")

    with pytest.raises(ConstitutionError, match="malformed substrate manifest"):
        run_constitution_evolve(tmp_path)


@pytest.mark.skipif(not DEPOT_AVAILABLE, reason="smartscript-depot not installed")
def test_run_constitution_evolve_rejects_non_dict_substrate_manifest(tmp_path: Path) -> None:
    manifest_path = tmp_path / DEFAULT_MANIFEST_REL
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text("[1, 2, 3]\n", encoding="utf-8")

    with pytest.raises(ConstitutionError, match="must be a JSON object"):
        run_constitution_evolve(tmp_path)


def test_constitution_review_smartscript_rejects_invalid_ctx(tmp_path: Path) -> None:
    script = ConstitutionReviewSmartScript(repo_root=tmp_path)
    with pytest.raises(TypeError, match="ctx must be a mapping"):
        script.run("not-a-dict")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="ctx\\['inputs'\\] must be a mapping"):
        script.run({"inputs": ["not-a-dict"]})
