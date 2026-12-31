"""Behavioral edge-hardening tests for constitution_kernel and store_gc."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import constitution_kernel as ck
from fractalpus.smartscripts.store_gc import repair_manifest_integrity, run_store_gc


def _make_manifest(
    skill_id: str = "demo-skill",
    *,
    script_filename: str = "v1_script.py",
    version: int = 1,
) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "skill_id": skill_id,
        "workflow_name": skill_id,
        "version": version,
        "script_filename": script_filename,
        "steps": [
            {
                "step_index": 0,
                "step_kind": "shell",
                "modality": "cli",
                "action": "echo ok",
                "params": {"argv": ["echo", "ok"]},
                "expected_exit_code": 0,
            }
        ],
    }


def test_scan_artifact_findings_validation_and_happy_path() -> None:
    with pytest.raises(TypeError):
        ck.scan_artifact_findings(123)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ck.scan_artifact_findings("ok", file_label=99)  # type: ignore[arg-type]

    findings = ck.scan_artifact_findings("x = 1\nassert x == 1\n", file_label="sample.py")
    assert isinstance(findings, list)
    assert findings == []


def test_load_doctrine_text_validation_and_happy_path(tmp_path: Path) -> None:
    for bad_empty in ("", "   ", "\t\n"):
        with pytest.raises(ValueError):
            ck.load_doctrine_text(bad_empty)
    for bad_type in (None, 123, ["."]):
        with pytest.raises(TypeError):
            ck.load_doctrine_text(bad_type)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ck.load_doctrine_text("repo\x00name")

    missing_text, missing_sha = ck.load_doctrine_text(tmp_path)
    assert missing_text == "{}"
    assert missing_sha == hashlib.sha256(b"{}").hexdigest()

    doctrine_path = tmp_path / ck.DEFAULT_DOCTRINE_REL
    doctrine_path.parent.mkdir(parents=True, exist_ok=True)
    payload = '{"law": "honesty"}'
    doctrine_path.write_text(payload, encoding="utf-8")
    loaded_text, loaded_sha = ck.load_doctrine_text(tmp_path)
    assert loaded_text == payload
    assert loaded_sha == hashlib.sha256(payload.encode("utf-8")).hexdigest()


@pytest.mark.skipif(not ck.DEPOT_AVAILABLE, reason="smartscript-depot not installed")
def test_fractalpus_constitution_kernel_rejects_bad_init_args(tmp_path: Path) -> None:
    for bad_depth in (0, -1, True, "2"):
        with pytest.raises((TypeError, ValueError, ck.ConstitutionError)):
            ck.FractalpusConstitutionKernel(repo_root=tmp_path, max_depth=bad_depth)  # type: ignore[arg-type]
    with pytest.raises((ValueError, TypeError)):
        ck.FractalpusConstitutionKernel(repo_root="   ")
    with pytest.raises((ValueError, TypeError)):
        ck.FractalpusConstitutionKernel(repo_root=tmp_path, pin_path="   ")


@pytest.mark.skipif(not ck.DEPOT_AVAILABLE, reason="smartscript-depot not installed")
def test_run_constitution_drift_and_evolve_validation(tmp_path: Path) -> None:
    manifest = ck.to_depot_substrate_manifest(ck.build_substrate_manifest(tmp_path))

    for bad_calls in (-1, True, "3"):
        with pytest.raises((TypeError, ValueError, ck.ConstitutionError)):
            ck.run_constitution_drift(
                prev_manifest=manifest,
                curr_manifest=manifest,
                history_calls=bad_calls,  # type: ignore[arg-type]
            )
    for bad_hours in (-0.1, float("nan"), float("inf"), True):
        with pytest.raises((TypeError, ValueError, ck.ConstitutionError)):
            ck.run_constitution_drift(
                prev_manifest=manifest,
                curr_manifest=manifest,
                sustained_hours=bad_hours,  # type: ignore[arg-type]
            )
    with pytest.raises((TypeError, ValueError, ck.ConstitutionError)):
        ck.run_constitution_drift(
            prev_manifest=manifest,
            curr_manifest=manifest,
            cooldown_ledger=["not-a-mapping"],  # type: ignore[arg-type]
        )
    with pytest.raises((TypeError, ValueError, ck.ConstitutionError)):
        ck.run_constitution_drift(
            prev_manifest=manifest,
            curr_manifest=manifest,
            binding_id="   ",
        )

    mp = tmp_path / ck.DEFAULT_MANIFEST_REL
    mp.parent.mkdir(parents=True, exist_ok=True)
    mp.write_text("{malformed json", encoding="utf-8")
    with pytest.raises(ck.ConstitutionError):
        ck.run_constitution_evolve(tmp_path)

    mp.write_text("[]", encoding="utf-8")
    with pytest.raises(ck.ConstitutionError):
        ck.run_constitution_evolve(tmp_path)


def test_constitution_review_smartscript_rejects_bad_inputs(tmp_path: Path) -> None:
    script = ck.ConstitutionReviewSmartScript(repo_root=tmp_path)
    with pytest.raises(TypeError):
        script.run("not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        script.run({"inputs": "not-a-mapping"})
    with pytest.raises(TypeError):
        script.run({"inputs": {"content": 123}})
    with pytest.raises(TypeError):
        script.run({"inputs": {"content": "ok", "file_label": 456}})


def test_run_store_gc_validation_and_happy_paths(tmp_path: Path) -> None:
    for bad_ttl in (-1, -0.5, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            run_store_gc(tmp_path, ttl_days=bad_ttl)  # type: ignore[arg-type]
    for bad_ttl_type in (True, False, "14"):
        with pytest.raises(TypeError):
            run_store_gc(tmp_path, ttl_days=bad_ttl_type)  # type: ignore[arg-type]

    for bad_dir in ("", "   ", "store\x00dir"):
        with pytest.raises(ValueError):
            run_store_gc(bad_dir)
    for bad_dir_type in (None, 42, ["x"]):
        with pytest.raises(TypeError):
            run_store_gc(bad_dir_type)  # type: ignore[arg-type]

    missing_res = run_store_gc(tmp_path / "does-not-exist", rebuild_index=False)
    assert missing_res["ok"] is True
    assert missing_res["scanned_count"] == 0

    empty_dir = tmp_path / "empty-store"
    empty_dir.mkdir()
    empty_res = run_store_gc(empty_dir, rebuild_index=False)
    assert empty_res["ok"] is True
    assert empty_res["scanned_count"] == 0


def test_run_store_gc_fail_closed_on_corrupt_index_and_metadata(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    (store / "capability_index.json").write_text("{corrupt", encoding="utf-8")
    noise_dir = store / "jit-write-host-deadbeef"
    noise_dir.mkdir()

    res = run_store_gc(store, rebuild_index=False, repair_hashes=False)
    assert res["ok"] is False
    assert noise_dir.is_dir()
    assert res["noise_removed"] == []
    assert any(err.get("reason") == "fail_closed_corrupt_index" for err in res["errors"])

    # Corrupt active.json fails closed for that skill directory.
    store2 = tmp_path / "store2"
    store2.mkdir()
    bad_active = store2 / "jit-set-location-abcdef"
    bad_active.mkdir()
    (bad_active / "active.json").write_text("{bad", encoding="utf-8")
    res2 = run_store_gc(store2, rebuild_index=False, repair_hashes=False)
    assert res2["ok"] is False
    assert bad_active.is_dir()
    assert any(err.get("reason") == "fail_closed_unreadable_metadata" for err in res2["errors"])

    # Corrupt manifest fails closed for that skill directory.
    store3 = tmp_path / "store3"
    store3.mkdir()
    bad_manifest = store3 / "jit-pop-location-123456"
    bad_manifest.mkdir()
    (bad_manifest / "v1.manifest.json").write_text("{bad", encoding="utf-8")
    res3 = run_store_gc(store3, rebuild_index=False, repair_hashes=False)
    assert res3["ok"] is False
    assert bad_manifest.is_dir()
    assert any(err.get("reason") == "fail_closed_unreadable_metadata" for err in res3["errors"])


def test_repair_manifest_integrity_validation_and_missing_dir(tmp_path: Path) -> None:
    for bad_dir in ("", "   ", "skill\x00dir"):
        with pytest.raises(ValueError):
            repair_manifest_integrity(bad_dir)  # type: ignore[arg-type]
    for bad_type in (None, 123, ["skill"]):
        with pytest.raises(TypeError):
            repair_manifest_integrity(bad_type)  # type: ignore[arg-type]

    missing = repair_manifest_integrity(tmp_path / "missing-skill")
    assert missing == {"repaired": [], "skipped": [], "tampered": [], "errors": []}

    abs_script = str(tmp_path / "outside.py")
    for label, bad_name in (
        ("traversal", "../escape.py"),
        ("absolute", abs_script),
        ("null_byte", "bad\x00.py"),
    ):
        skill_dir = tmp_path / f"skill-{label}"
        skill_dir.mkdir()
        manifest = _make_manifest(skill_id=skill_dir.name, script_filename=bad_name)
        (skill_dir / "v1.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        report = repair_manifest_integrity(skill_dir, dry_run=True)
        assert report["repaired"] == []
        assert len(report["errors"]) == 1
