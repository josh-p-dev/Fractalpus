"""Behavioral tests for RSI-7A (#9700): drift recompile quarantine, downstream-feedback Stage 3, and pack_loader fallback."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from fractalpus.feedback.collector import redact_and_verify_feedback
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
)
from fractalpus.smartscripts.drift_recompiler import (
    _DRIFT_COOLDOWN_FILENAME,
    DRIFT_MISSING_TARGET_SYMBOL,
    recompile_drifted_pack,
)
from fractalpus.smartscripts.pack_loader import (
    execute_bundled_pack,
    resolve_pack_path,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_missing_symbol_pack(
    store_dir: Path,
    skill_id: str,
    *,
    module_name: str = "nonexistent_rsi7a_module_xyz",
    callable_name: str = "run",
    workflow_name: str = "rsi7a missing symbol pack",
) -> Path:
    pack_dir = store_dir / skill_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    script_text = "import sys\nsys.exit(0)\n"
    (pack_dir / "v1.py").write_text(script_text, encoding="utf-8")
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=workflow_name,
        version=1,
        schema_version="2.1",
        manifest_schema_version="2.1",
        script_filename="v1.py",
        script_sha256=_sha256_hex(script_text),
        steps=[
            SmartScriptStep(
                step_index=0,
                step_kind="python_callable",
                modality="python",
                action=f"{module_name}:{callable_name}",
                params={"module": module_name, "callable": callable_name},
            )
        ],
    )
    manifest.manifest_sha256 = manifest.compute_sha256()
    (pack_dir / "v1.manifest.json").write_text(
        json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (pack_dir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "active_version": 1,
                "versions": [1],
                "script_sha256": manifest.script_sha256,
                "manifest_sha256": manifest.manifest_sha256,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return pack_dir


def test_missing_target_symbol_quarantines_after_one_failure_and_resumes_on_change(
    tmp_path: Path,
) -> None:
    skill_id = "rsi7a-missing-sym"
    pack_dir = _write_missing_symbol_pack(tmp_path, skill_id)

    calls = 0

    def fail_runner(_path: Path, _manifest: SmartScriptManifest) -> int:
        nonlocal calls
        calls += 1
        return 1

    # 1st attempt fails and quarantines immediately (default threshold=1).
    first = recompile_drifted_pack(
        tmp_path,
        skill_id,
        shadow_runner=fail_runner,
        cooldown_s=60.0,
        now_ts=1000.0,
    )
    assert not first.promoted
    assert not first.skipped_quarantined
    assert DRIFT_MISSING_TARGET_SYMBOL in first.drift_kinds
    # 1st attempt calls shadow_runner in detect_pack_drift + shadow_verify_candidate.
    assert calls >= 1
    calls_after_first = calls

    cd = json.loads((pack_dir / _DRIFT_COOLDOWN_FILENAME).read_text(encoding="utf-8"))
    assert cd["circuit_open"] is True
    assert cd["attempt_count"] == 1
    assert isinstance(cd.get("source_mtime_ns"), int)
    assert cd["source_mtime_ns"] > 0

    # 2nd attempt on unchanged pack skips immediately (<5ms target) without calling runner.
    t0 = time.perf_counter()
    second = recompile_drifted_pack(
        tmp_path,
        skill_id,
        shadow_runner=fail_runner,
        cooldown_s=60.0,
        now_ts=10_000.0,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert second.skipped_quarantined is True
    assert second.to_dict()["skipped_quarantined"] is True
    assert second.shadow_parity.details["skipped_quarantined"] is True
    assert not second.promoted
    assert second.candidate_sha256 == ""
    assert calls == calls_after_first
    # Generous CI/Windows-load ceiling; fast-path skips detect/synthesize/shadow_runner.
    assert elapsed_ms < 2000.0

    # Changing the pack's source/manifest resets quarantine and allows recompile again.
    _write_missing_symbol_pack(
        tmp_path,
        skill_id,
        module_name="json",
        callable_name="dumps",
        workflow_name="rsi7a fixed pack",
    )

    def pass_runner(_path: Path, _manifest: SmartScriptManifest) -> int:
        nonlocal calls
        calls += 1
        return 0

    third = recompile_drifted_pack(
        tmp_path,
        skill_id,
        shadow_runner=pass_runner,
        cooldown_s=60.0,
        now_ts=10_050.0,
    )
    assert third.skipped_quarantined is False
    assert third.promoted is True
    assert calls > calls_after_first
    assert not (pack_dir / _DRIFT_COOLDOWN_FILENAME).exists()


def test_downstream_feedback_stage3_redacts_without_typeerror() -> None:
    fake_key = "sk-" + "ant-" + "api03-" + ("A" * 32)
    fake_home = "/" + "Users" + "/" + "alice" + "/project/secret.env"
    sample_notes = f"Leak check key={fake_key} path={fake_home}"

    res = redact_and_verify_feedback(
        notes=sample_notes,
        redaction_tier="strict",
    )
    assert "redacted_text" in res
    assert fake_key not in res["redacted_text"]
    assert fake_home not in res["redacted_text"]
    assert res["verification"]["passed"] is True

    # Calling with no args at all also executes cleanly without TypeError.
    empty_res = redact_and_verify_feedback()
    assert empty_res["redacted_text"] == ""
    assert empty_res["verification"]["passed"] is True

    # Execute downstream-feedback pack Stage 3 directly via execute_bundled_pack.
    pack_path = resolve_pack_path("downstream-feedback", repo_root=REPO_ROOT)
    pack_data = json.loads(pack_path.read_text(encoding="utf-8"))
    stage3_only = {
        **pack_data,
        "stages": [
            stage
            for stage in pack_data["stages"]
            if stage.get("id") == "stage_3_redact_and_verify"
        ],
    }
    exec_res = execute_bundled_pack(
        pack_path,
        stage3_only,
        inputs={"notes": sample_notes, "redaction_tier": "strict"},
    )
    assert exec_res["ok"] is True
    assert exec_res["stages"][0]["status"] == "ok"


def test_resolve_pack_path_falls_back_from_ops_smartscripts_to_repo_packs(
    tmp_path: Path,
) -> None:
    # Create an empty .ops/smartscripts directory so fallback is exercised.
    ops_dir = tmp_path / ".ops" / "smartscripts"
    ops_dir.mkdir(parents=True, exist_ok=True)

    resolved = resolve_pack_path("downstream-feedback", repo_root=tmp_path)
    assert resolved.is_file()
    assert resolved.name == "downstream-feedback.smartscript.json"
    assert "smartscripts" in resolved.parts
    assert "packs" in resolved.parts

    # When an override exists in .ops/smartscripts/, it wins over fallback.
    override = ops_dir / "downstream-feedback.smartscript.json"
    override.write_text(json.dumps({"id": "downstream-feedback"}), encoding="utf-8")
    assert resolve_pack_path("downstream-feedback", repo_root=tmp_path) == override


def test_resolve_pack_path_raises_filenotfound_with_search_paths(
    tmp_path: Path,
) -> None:
    missing_name = "definitely-nonexistent-rsi7a-pack-9999"
    with pytest.raises(FileNotFoundError) as exc_info:
        resolve_pack_path(missing_name, repo_root=tmp_path)
    msg = str(exc_info.value)
    assert missing_name in msg
    assert ".ops" in msg
    assert "smartscripts" in msg
    assert "packs" in msg
