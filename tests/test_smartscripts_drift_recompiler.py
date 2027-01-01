"""Real behavioral tests for CR-2 (#5652): Closed-Loop SmartScript Drift Auto-Recompiler.

Covers:
1. Detection and classification of all 3 drift classes:
   - ``exit_code_mismatch``
   - ``missing_target_symbol``
   - ``schema_or_sha_drift``
2. Shadow-verify rejection leaving active pack byte-for-byte untouched + receipt.
3. Verified candidate atomic promotion + SHA-256 integrity + receipt.
4. Rollback safety via ``post_swap_hook`` failure seam + receipt.
5. Live runtime entrypoint consumption via ``heal_fleet_smartscripts`` and
   ``run_autopilot_smartscript_heal_tick`` (both fast path and end-to-end drift
   recompilation when ``degraded_before`` is empty).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
    generate_script_source,
)
from fractalpus.smartscripts.drift_recompiler import (
    DEFAULT_COMPILER_ABI,
    DRIFT_EXIT_CODE_MISMATCH,
    DRIFT_MISSING_TARGET_SYMBOL,
    DRIFT_RECOMPILE_RECEIPTS_FILENAME,
    DRIFT_SCHEMA_OR_SHA_DRIFT,
    PROVENANCE_SYNTHETIC,
    detect_pack_drift,
    recompile_drifted_pack,
    scan_drifted_packs,
)
from fractalpus.smartscripts.fleet_pack_healer import (
    FLEET_HEAL_RECEIPTS_FILENAME,
    heal_fleet_smartscripts,
    run_autopilot_smartscript_heal_tick,
)


def _make_clean_shell_step() -> SmartScriptStep:
    return SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="noop_ok",
        params={"argv": [sys.executable, "-c", "pass"]},
        expected_exit_code=0,
        timeout_s=15.0,
    )


def _write_pack(
    store_dir: Path,
    skill_id: str,
    *,
    steps: list[SmartScriptStep] | None = None,
    version: int = 1,
    schema_version: str = "2.1",
    compiler_abi: str = DEFAULT_COMPILER_ABI,
    script_override: str | None = None,
    manifest_sha_override: str | None = None,
    active_overrides: dict[str, Any] | None = None,
    store_for_source: Path | None = None,
) -> Path:
    pack_dir = store_dir / skill_id
    pack_dir.mkdir(parents=True, exist_ok=True)

    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=f"workflow-{skill_id}",
        version=version,
        schema_version=schema_version,
        manifest_schema_version=schema_version,
        compiler_abi=compiler_abi,
        steps=list(steps) if steps is not None else [_make_clean_shell_step()],
        provenance=PROVENANCE_SYNTHETIC,
        script_filename=f"v{version}.py",
        degraded=False,
        enabled=True,
    )
    source = (
        script_override
        if script_override is not None
        else generate_script_source(manifest, store_dir=store_for_source or store_dir)
    )
    script_path = pack_dir / f"v{version}.py"
    script_path.write_text(source, encoding="utf-8")

    manifest.script_sha256 = _sha256_hex(source)
    computed_manifest_sha = manifest.compute_sha256()
    manifest.manifest_sha256 = (
        manifest_sha_override if manifest_sha_override is not None else computed_manifest_sha
    )
    manifest_path = pack_dir / f"v{version}.manifest.json"
    manifest_path.write_text(
        json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    active_payload: dict[str, Any] = {
        "skill_id": skill_id,
        "active_version": version,
        "versions": [version],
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


def _snapshot_dir_bytes(directory: Path) -> dict[str, bytes]:
    return {
        p.name: p.read_bytes()
        for p in sorted(directory.iterdir(), key=lambda x: x.name)
        if p.is_file()
    }


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    assert path.is_file(), f"expected JSONL receipt file at {path}"
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


# ---------------------------------------------------------------------------
# 1. Clean baseline + all 3 drift classes detected & classified
# ---------------------------------------------------------------------------


def test_clean_pack_reports_no_drift(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    pack_dir = _write_pack(store_dir, "clean-skill")

    report = detect_pack_drift(pack_dir, repo_root=tmp_path)
    assert report.drifted is False
    assert report.drift_kinds == []
    assert report.findings == []
    assert scan_drifted_packs(store_dir, repo_root=tmp_path) == []


def test_detect_exit_code_mismatch_real_subprocess(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    pack_dir = _write_pack(
        store_dir,
        "exit-fail-real",
        script_override="import sys\nsys.exit(7)\n",
    )

    report = detect_pack_drift(
        pack_dir,
        repo_root=tmp_path,
        check_exit_code=True,
        expected_exit_code=0,
    )
    assert report.drifted is True
    assert DRIFT_EXIT_CODE_MISMATCH in report.drift_kinds
    exit_findings = [f for f in report.findings if f.drift_kind == DRIFT_EXIT_CODE_MISMATCH]
    assert len(exit_findings) == 1
    assert exit_findings[0].expected == 0
    assert exit_findings[0].actual == 7


def test_detect_exit_code_mismatch_via_shadow_runner(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    pack_dir = _write_pack(store_dir, "exit-fail-runner")

    report = detect_pack_drift(
        pack_dir,
        repo_root=tmp_path,
        expected_exit_code=0,
        shadow_runner=lambda _script, _manifest: (3, "boom"),
    )
    assert report.drifted is True
    assert DRIFT_EXIT_CODE_MISMATCH in report.drift_kinds
    exit_findings = [f for f in report.findings if f.drift_kind == DRIFT_EXIT_CODE_MISMATCH]
    assert exit_findings[0].actual == 3


def test_detect_missing_target_symbol_python_callable(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    missing_step = SmartScriptStep(
        step_index=0,
        step_kind="python_callable",
        modality="api",
        action="nonexistent_cr2_pkg_5652.submod:missing_fn",
        params={
            "module": "nonexistent_cr2_pkg_5652.submod",
            "callable": "missing_fn",
        },
    )
    pack_dir = _write_pack(store_dir, "missing-py-symbol", steps=[missing_step])

    report = detect_pack_drift(pack_dir, repo_root=tmp_path)
    assert report.drifted is True
    assert DRIFT_MISSING_TARGET_SYMBOL in report.drift_kinds
    sym_findings = [f for f in report.findings if f.drift_kind == DRIFT_MISSING_TARGET_SYMBOL]
    assert len(sym_findings) == 1
    assert sym_findings[0].step_index == 0


def test_detect_missing_target_symbol_script_and_cli(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"

    missing_script_step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="run_missing_script",
        params={"argv": [sys.executable, "does_not_exist_cr2_5652.py"]},
    )
    script_pack = _write_pack(
        store_dir, "missing-script-path", steps=[missing_script_step]
    )
    script_report = detect_pack_drift(script_pack, repo_root=tmp_path)
    assert script_report.drifted is True
    assert DRIFT_MISSING_TARGET_SYMBOL in script_report.drift_kinds

    missing_cli_step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="run_missing_cli",
        params={"argv": ["nonexistent-cr2-cli-binary-5652", "--version"]},
    )
    cli_pack = _write_pack(store_dir, "missing-cli-bin", steps=[missing_cli_step])
    cli_report = detect_pack_drift(cli_pack, repo_root=tmp_path)
    assert cli_report.drifted is True
    assert DRIFT_MISSING_TARGET_SYMBOL in cli_report.drift_kinds


def test_detect_schema_or_sha_drift_unsupported_schema(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    pack_dir = _write_pack(
        store_dir,
        "legacy-schema",
        schema_version="1.0",
    )

    report = detect_pack_drift(pack_dir, repo_root=tmp_path)
    assert report.drifted is True
    assert DRIFT_SCHEMA_OR_SHA_DRIFT in report.drift_kinds
    schema_findings = [
        f for f in report.findings if f.drift_kind == DRIFT_SCHEMA_OR_SHA_DRIFT
    ]
    assert any(f.actual == "1.0" for f in schema_findings)


def test_detect_schema_or_sha_drift_tampered_script_and_manifest(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"

    tampered_script_pack = _write_pack(store_dir, "tampered-script")
    (tampered_script_pack / "v1.py").write_text("# tampered bytes\n", encoding="utf-8")
    r_script = detect_pack_drift(tampered_script_pack, repo_root=tmp_path)
    assert r_script.drifted is True
    assert DRIFT_SCHEMA_OR_SHA_DRIFT in r_script.drift_kinds

    tampered_manifest_pack = _write_pack(
        store_dir,
        "tampered-manifest",
        manifest_sha_override="0" * 64,
    )
    r_manifest = detect_pack_drift(tampered_manifest_pack, repo_root=tmp_path)
    assert r_manifest.drifted is True
    assert DRIFT_SCHEMA_OR_SHA_DRIFT in r_manifest.drift_kinds


# ---------------------------------------------------------------------------
# 2. Shadow-verify rejection leaves active pack untouched
# ---------------------------------------------------------------------------


def test_shadow_verify_rejection_leaves_active_pack_untouched(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    pack_dir = _write_pack(store_dir, "reject-shadow", schema_version="1.0")
    before = _snapshot_dir_bytes(pack_dir)

    outcome = recompile_drifted_pack(
        store_dir,
        "reject-shadow",
        repo_root=tmp_path,
        provenance=PROVENANCE_SYNTHETIC,
        shadow_runner=lambda _script, _manifest: (1, "parity mismatch"),
    )

    assert outcome.promoted is False
    assert outcome.rolled_back is False
    assert outcome.shadow_parity.passed is False
    assert outcome.provenance == PROVENANCE_SYNTHETIC
    assert DRIFT_SCHEMA_OR_SHA_DRIFT in outcome.drift_kinds

    after = _snapshot_dir_bytes(pack_dir)
    assert ".drift_cooldown.json" in after
    assert {k: v for k, v in after.items() if k != ".drift_cooldown.json"} == before
    cooldown = json.loads(after[".drift_cooldown.json"].decode("utf-8"))
    assert cooldown["attempt_count"] == 1
    assert cooldown["circuit_open"] is False
    assert isinstance(cooldown["content_hash"], str) and cooldown["content_hash"]
    assert cooldown["cooldown_until_ts"] > cooldown["last_attempt_ts"]
    assert DRIFT_SCHEMA_OR_SHA_DRIFT in cooldown["drift_kinds"]
    assert cooldown["last_error"]

    receipts = _read_jsonl(store_dir / DRIFT_RECOMPILE_RECEIPTS_FILENAME)
    assert len(receipts) == 1
    rc = receipts[0]
    assert rc["schema_version"] == "1.0"
    assert rc["skill_id"] == "reject-shadow"
    assert rc["promoted"] is False
    assert rc["rolled_back"] is False
    assert rc["provenance"] == PROVENANCE_SYNTHETIC
    assert rc["shadow_parity"]["passed"] is False


# ---------------------------------------------------------------------------
# 3. Verified candidate atomic promotion + SHA-256 integrity
# ---------------------------------------------------------------------------


def test_verified_candidate_promotes_atomically_with_sha256_integrity(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "smartscripts"
    pack_dir = _write_pack(
        store_dir,
        "promote-clean",
        schema_version="1.0",
        steps=[_make_clean_shell_step()],
    )
    assert detect_pack_drift(pack_dir, repo_root=tmp_path).drifted is True

    outcome = recompile_drifted_pack(
        store_dir,
        "promote-clean",
        repo_root=tmp_path,
        provenance=PROVENANCE_SYNTHETIC,
    )

    assert outcome.promoted is True
    assert outcome.rolled_back is False
    assert outcome.candidate_version == 2
    assert outcome.shadow_parity.passed is True
    assert outcome.shadow_parity.sha256_verified is True
    assert outcome.shadow_parity.exit_code == 0

    active = json.loads((pack_dir / "active.json").read_text(encoding="utf-8"))
    assert active["active_version"] == 2
    assert active["script_sha256"] == _sha256_hex(
        (pack_dir / "v2.py").read_text(encoding="utf-8")
    )
    assert active["manifest_sha256"] == outcome.candidate_sha256

    post_report = detect_pack_drift(pack_dir, repo_root=tmp_path)
    assert post_report.drifted is False
    assert post_report.drift_kinds == []

    receipts = _read_jsonl(store_dir / DRIFT_RECOMPILE_RECEIPTS_FILENAME)
    assert len(receipts) == 1
    rc = receipts[0]
    assert rc["schema_version"] == "1.0"
    assert rc["skill_id"] == "promote-clean"
    assert rc["promoted"] is True
    assert rc["rolled_back"] is False
    assert rc["provenance"] == PROVENANCE_SYNTHETIC
    assert rc["candidate_sha256"] == active["manifest_sha256"]


# ---------------------------------------------------------------------------
# 4. Rollback safety on simulated swap / post-swap failure
# ---------------------------------------------------------------------------


def test_post_swap_hook_failure_rolls_back_byte_for_byte(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"
    pack_dir = _write_pack(
        store_dir,
        "rollback-skill",
        schema_version="1.0",
        steps=[_make_clean_shell_step()],
    )
    before = _snapshot_dir_bytes(pack_dir)
    hook_called: list[bool] = []

    def _failing_hook(swapped_dir: Path) -> None:
        hook_called.append(True)
        # Confirm swap actually wrote v2 before the failure triggered rollback.
        assert (swapped_dir / "v2.py").is_file()
        raise RuntimeError("simulated post-swap integrity fault")

    outcome = recompile_drifted_pack(
        store_dir,
        "rollback-skill",
        repo_root=tmp_path,
        provenance=PROVENANCE_SYNTHETIC,
        post_swap_hook=_failing_hook,
    )

    assert hook_called == [True]
    assert outcome.promoted is False
    assert outcome.rolled_back is True
    assert "simulated post-swap integrity fault" in outcome.error

    after = _snapshot_dir_bytes(pack_dir)
    assert ".drift_cooldown.json" in after
    assert {k: v for k, v in after.items() if k != ".drift_cooldown.json"} == before
    cooldown = json.loads(after[".drift_cooldown.json"].decode("utf-8"))
    assert cooldown["attempt_count"] == 1
    assert cooldown["circuit_open"] is False
    assert isinstance(cooldown["content_hash"], str) and cooldown["content_hash"]
    assert cooldown["cooldown_until_ts"] > cooldown["last_attempt_ts"]
    assert DRIFT_SCHEMA_OR_SHA_DRIFT in cooldown["drift_kinds"]
    assert cooldown["last_error"]

    receipts = _read_jsonl(store_dir / DRIFT_RECOMPILE_RECEIPTS_FILENAME)
    assert len(receipts) == 1
    rc = receipts[0]
    assert rc["schema_version"] == "1.0"
    assert rc["promoted"] is False
    assert rc["rolled_back"] is True
    assert rc["provenance"] == PROVENANCE_SYNTHETIC


# ---------------------------------------------------------------------------
# 5. Live runtime entrypoint consumption (fleet_pack_healer)
# ---------------------------------------------------------------------------


def test_heal_fleet_fast_path_when_no_degraded_or_drifted_packs(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "smartscripts"
    _write_pack(store_dir, "healthy-pack", steps=[_make_clean_shell_step()])

    report = heal_fleet_smartscripts(
        tmp_path,
        store_dir=store_dir,
        provenance=PROVENANCE_SYNTHETIC,
    )
    assert report.skipped_fast_path is True
    assert report.duration_ms < 500.0
    assert report.degraded_before == []
    assert report.drifted_before == []
    assert report.recompiled == []
    assert report.recompile_failed == []


def test_heal_fleet_smartscripts_recompiles_drifted_pack_without_degraded(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "smartscripts"
    _write_pack(
        store_dir,
        "fleet-drift-skill",
        schema_version="1.0",
        steps=[_make_clean_shell_step()],
    )

    report = heal_fleet_smartscripts(
        tmp_path,
        store_dir=store_dir,
        provenance=PROVENANCE_SYNTHETIC,
    )
    assert report.skipped_fast_path is False
    assert report.degraded_before == []
    assert "fleet-drift-skill" in report.drifted_before
    assert "fleet-drift-skill" in report.recompiled
    assert report.recompile_failed == []
    assert len(report.recompile_outcomes) == 1
    assert report.recompile_outcomes[0]["promoted"] is True

    drift_receipts = _read_jsonl(store_dir / DRIFT_RECOMPILE_RECEIPTS_FILENAME)
    assert len(drift_receipts) == 1
    assert drift_receipts[0]["skill_id"] == "fleet-drift-skill"
    assert drift_receipts[0]["promoted"] is True

    fleet_receipts = _read_jsonl(store_dir / FLEET_HEAL_RECEIPTS_FILENAME)
    assert len(fleet_receipts) == 1
    assert "fleet-drift-skill" in fleet_receipts[0]["drifted_before"]
    assert "fleet-drift-skill" in fleet_receipts[0]["recompiled"]


def test_autopilot_tick_recompiles_drifted_pack_then_hits_fast_path(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "smartscripts"
    _write_pack(
        store_dir,
        "autopilot-drift-skill",
        schema_version="1.0",
        steps=[_make_clean_shell_step()],
    )

    first = run_autopilot_smartscript_heal_tick(
        tmp_path,
        store_dir=store_dir,
        provenance=PROVENANCE_SYNTHETIC,
    )
    assert first["ok"] is True
    assert first["skipped_fast_path"] is False
    assert first["degraded_before"] == []
    assert "autopilot-drift-skill" in first["drifted_before"]
    assert "autopilot-drift-skill" in first["recompiled"]
    assert first["recompile_failed"] == []

    drift_receipts = _read_jsonl(store_dir / DRIFT_RECOMPILE_RECEIPTS_FILENAME)
    assert len(drift_receipts) == 1
    assert drift_receipts[0]["promoted"] is True
    assert drift_receipts[0]["provenance"] == PROVENANCE_SYNTHETIC

    second = run_autopilot_smartscript_heal_tick(
        tmp_path,
        store_dir=store_dir,
        provenance=PROVENANCE_SYNTHETIC,
    )
    assert second["ok"] is True
    assert second["skipped_fast_path"] is True
    assert second["duration_ms"] < 500.0
    assert second["drifted_before"] == []
    assert second["recompiled"] == []
