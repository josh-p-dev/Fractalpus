"""Real behavioral tests for ZM-2 (#7818): Shadow-Verified Self-Healing Recompiler.

Covers:
1. Valid repair candidate passes shadow verification (real disk temp store, real
   SHA-256 sealing, real subprocess execution of generated script) and hot-swaps
   cleanly via ``self_heal_drifted_pack``.
2. Valid repair candidate via ``drift_recompiler.recompile_drifted_pack`` with
   ``repair_synthesizer`` and ``fixture_checks`` promotes a new version, updates
   ``active.json``, and writes a receipt in ``drift_recompile_receipts.jsonl``.
3. Broken repair candidate failing shadow verification due to non-zero exit code
   is rejected fail-closed with last known-good ``active.json``, manifest, and
   script bytes preserved byte-for-byte.
4. Broken repair candidate failing shadow verification due to fixture mismatch
   is rejected fail-closed with last known-good ``active.json``, manifest, and
   script bytes preserved byte-for-byte.
5. Corrupted SHA-256 or unsupported schema version in ``verify_repair_candidate``
   / ``synthesize_repair_candidate`` / ``self_heal_drifted_pack`` is rejected
   fail-closed.
6. Synthesizer raising an exception or returning ``None`` / invalid type fails
   closed cleanly via both ``self_heal_drifted_pack`` and
   ``drift_recompiler.recompile_drifted_pack`` without mutating the active pack.
7. ``dry_run=True`` executes synthesis and shadow verification without promoting
   or modifying the active pack.
8. ``auto_recompile_drifted_packs`` end-to-end handles both a promotable
   drifted pack and a failing-repair drifted pack in the same store, writing
   receipts for both, promoting only the verified pack, and preserving the
   failed pack byte-for-byte.
9. ``synthesize_repair_candidate`` normalizes legacy schema versions (``"1.0"``
   and ``"2.0"``) and records ``StepRepairCandidate`` deltas accurately when
   steps change.
"""

from __future__ import annotations

import json
import subprocess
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
    DRIFT_RECOMPILE_RECEIPTS_FILENAME,
    PROVENANCE_SYNTHETIC,
    auto_recompile_drifted_packs,
    detect_pack_drift,
    recompile_drifted_pack,
)
from fractalpus.smartscripts.self_healing_recompiler import (
    DEFAULT_SCHEMA_VERSION,
    StepRepairCandidate,
    self_heal_drifted_pack,
    synthesize_repair_candidate,
    verify_repair_candidate,
)


def _make_shell_step(code: str = "print('ok')", *, action: str = "noop_ok") -> SmartScriptStep:
    return SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action=action,
        params={"argv": [sys.executable, "-c", code]},
        expected_exit_code=0,
        timeout_s=15.0,
    )


def _write_pack(
    store_dir: Path,
    skill_id: str,
    *,
    steps: list[SmartScriptStep] | None = None,
    version: int = 1,
    schema_version: str = DEFAULT_SCHEMA_VERSION,
    compiler_abi: str = DEFAULT_COMPILER_ABI,
    script_override: str | None = None,
    manifest_sha_override: str | None = None,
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
        steps=list(steps) if steps is not None else [_make_shell_step()],
        provenance=PROVENANCE_SYNTHETIC,
        script_filename=f"v{version}.py",
        degraded=False,
        enabled=True,
    )
    source = (
        script_override
        if script_override is not None
        else generate_script_source(manifest, store_dir=store_dir)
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
    (pack_dir / "active.json").write_text(
        json.dumps(active_payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return pack_dir


def _snapshot_pack_bytes(pack_dir: Path, *, version: int = 1) -> dict[str, bytes]:
    return {
        "active.json": (pack_dir / "active.json").read_bytes(),
        f"v{version}.manifest.json": (pack_dir / f"v{version}.manifest.json").read_bytes(),
        f"v{version}.py": (pack_dir / f"v{version}.py").read_bytes(),
    }


def _read_receipts(store_dir: Path) -> list[dict[str, Any]]:
    receipt_path = store_dir / DRIFT_RECOMPILE_RECEIPTS_FILENAME
    assert receipt_path.is_file()
    lines = [line for line in receipt_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _repair_to_passing_step(_report: Any, candidate: SmartScriptManifest) -> SmartScriptManifest:
    candidate.steps = [_make_shell_step("print('repaired_ok')", action="repaired_ok")]
    return candidate


def _repair_to_failing_exit(_report: Any, candidate: SmartScriptManifest) -> SmartScriptManifest:
    candidate.steps = [_make_shell_step("import sys; sys.exit(2)", action="broken_exit")]
    return candidate


def _subprocess_step_runner(
    _script_path: Path,
    manifest: SmartScriptManifest,
) -> dict[str, Any]:
    """Execute the candidate manifest's first shell step in a real subprocess."""
    argv = manifest.steps[0].params["argv"]
    proc = subprocess.run(argv, check=False, capture_output=True, text=True, timeout=15.0)
    return {
        "exit_code": int(proc.returncode),
        "stdout_tail": proc.stdout.strip(),
        "stderr_tail": proc.stderr.strip(),
    }


def test_self_heal_drifted_pack_promotes_sha_sealed_version(tmp_path: Path) -> None:
    store = tmp_path / "store"
    pack_dir = _write_pack(
        store,
        "alpha-heal",
        steps=[_make_shell_step("import sys; sys.exit(3)", action="drifted_exit")],
    )

    outcome = self_heal_drifted_pack(
        store,
        "alpha-heal",
        repair_synthesizer=_repair_to_passing_step,
        provenance=PROVENANCE_SYNTHETIC,
    )

    assert outcome.shadow_passed is True
    assert outcome.promoted is True
    assert outcome.rejected_fail_closed is False
    assert outcome.rolled_back is False
    assert outcome.candidate_version == 2
    assert outcome.exit_code == 0
    assert outcome.preserved_last_known_good is True
    assert len(outcome.synthesis.step_repairs) == 1
    assert outcome.synthesis.step_repairs[0].step_index == 0

    active = json.loads((pack_dir / "active.json").read_text(encoding="utf-8"))
    assert active["active_version"] == 2
    assert active["manifest_sha256"] == outcome.candidate_sha256
    assert active["script_sha256"] == outcome.script_sha256

    new_manifest = SmartScriptManifest.from_dict(
        json.loads((pack_dir / "v2.manifest.json").read_text(encoding="utf-8"))
    )
    ok, msg = new_manifest.verify_integrity(script_path=pack_dir / "v2.py")
    assert ok is True, msg
    assert new_manifest.version == 2
    assert new_manifest.parent_version == 1
    assert new_manifest.schema_version == DEFAULT_SCHEMA_VERSION


def test_recompile_drifted_pack_with_synthesizer_and_fixture_checks_promotes_and_writes_receipt(
    tmp_path: Path,
) -> None:
    store = tmp_path / "store"
    pack_dir = _write_pack(
        store,
        "beta-fixture",
        schema_version="2.0",
        steps=[_make_shell_step("import sys; sys.exit(4)", action="old_step")],
    )
    observed: list[str] = []

    def _fixture_check(
        script_path: Path,
        manifest: SmartScriptManifest,
        details: dict[str, Any],
    ) -> tuple[bool, str]:
        observed.append(manifest.skill_id)
        assert script_path.is_file()
        assert manifest.version == 2
        stdout_tail = str(details.get("stdout_tail") or details.get("stdout") or "")
        return ("repaired_ok" in stdout_tail or manifest.steps[0].action == "repaired_ok", "ok")

    outcome = recompile_drifted_pack(
        store,
        "beta-fixture",
        repair_synthesizer=_repair_to_passing_step,
        fixture_checks=[_fixture_check],
        provenance=PROVENANCE_SYNTHETIC,
    )

    assert outcome.promoted is True
    assert outcome.rolled_back is False
    assert outcome.shadow_parity.passed is True
    assert outcome.candidate_version == 2
    assert observed == ["beta-fixture"]

    active = json.loads((pack_dir / "active.json").read_text(encoding="utf-8"))
    assert active["active_version"] == 2
    assert active["manifest_sha256"] == outcome.candidate_sha256

    receipts = _read_receipts(store)
    assert len(receipts) == 1
    assert receipts[0]["skill_id"] == "beta-fixture"
    assert receipts[0]["promoted"] is True
    assert receipts[0]["candidate_version"] == 2
    assert receipts[0]["provenance"] == PROVENANCE_SYNTHETIC


def test_self_heal_rejects_nonzero_exit_candidate_fail_closed(tmp_path: Path) -> None:
    store = tmp_path / "store"
    pack_dir = _write_pack(
        store,
        "gamma-exit-fail",
        steps=[_make_shell_step("print('last_good')", action="last_good")],
    )
    before = _snapshot_pack_bytes(pack_dir)

    outcome = self_heal_drifted_pack(
        store,
        "gamma-exit-fail",
        repair_synthesizer=_repair_to_failing_exit,
        shadow_runner=_subprocess_step_runner,
        provenance=PROVENANCE_SYNTHETIC,
    )

    assert outcome.shadow_passed is False
    assert outcome.promoted is False
    assert outcome.rejected_fail_closed is True
    assert outcome.preserved_last_known_good is True
    assert outcome.exit_code == 2
    assert any("exit_code_mismatch" in m for m in outcome.mismatches)

    after = _snapshot_pack_bytes(pack_dir)
    assert after == before
    assert not (pack_dir / "v2.py").exists()
    assert not (pack_dir / "v2.manifest.json").exists()


def test_self_heal_rejects_fixture_mismatch_fail_closed(tmp_path: Path) -> None:
    store = tmp_path / "store"
    pack_dir = _write_pack(
        store,
        "delta-fixture-fail",
        steps=[_make_shell_step("print('last_good')", action="last_good")],
    )
    before = _snapshot_pack_bytes(pack_dir)

    def _failing_fixture(
        _script_path: Path,
        _manifest: SmartScriptManifest,
        _details: dict[str, Any],
    ) -> tuple[bool, str]:
        return False, "expected marker missing"

    outcome = self_heal_drifted_pack(
        store,
        "delta-fixture-fail",
        repair_synthesizer=_repair_to_passing_step,
        fixture_checks=[_failing_fixture],
        provenance=PROVENANCE_SYNTHETIC,
    )

    assert outcome.shadow_passed is False
    assert outcome.promoted is False
    assert outcome.rejected_fail_closed is True
    assert outcome.preserved_last_known_good is True
    assert any("fixture_check_0_failed" in m for m in outcome.mismatches)
    assert any("expected marker missing" in m for m in outcome.mismatches)

    after = _snapshot_pack_bytes(pack_dir)
    assert after == before
    assert not (pack_dir / "v2.py").exists()
    assert not (pack_dir / "v2.manifest.json").exists()


def test_verify_repair_candidate_rejects_corrupted_sha256_and_unsupported_schema(
    tmp_path: Path,
) -> None:
    store = tmp_path / "store"
    pack_dir = _write_pack(store, "epsilon-sha", steps=[_make_shell_step()])
    manifest_data = json.loads((pack_dir / "v1.manifest.json").read_text(encoding="utf-8"))
    manifest = SmartScriptManifest.from_dict(manifest_data)
    script_path = pack_dir / "v1.py"

    # Corrupt script SHA-256 on disk.
    script_path.write_text(
        script_path.read_text(encoding="utf-8") + "\n# tampered\n",
        encoding="utf-8",
    )
    passed_sha, mismatches_sha, _exit_sha, details_sha = verify_repair_candidate(
        script_path,
        manifest,
        expected_script_sha256=manifest.script_sha256,
    )
    assert passed_sha is False
    assert details_sha["sha256_verified"] is False
    assert any("sha" in m for m in mismatches_sha)

    # Unsupported schema version in verify_repair_candidate.
    bad_schema_manifest = SmartScriptManifest.from_dict(manifest_data)
    bad_schema_manifest.schema_version = "9.9-invalid"
    passed_schema, mismatches_schema, _exit_schema, _details_schema = verify_repair_candidate(
        script_path,
        bad_schema_manifest,
    )
    assert passed_schema is False
    assert any("unsupported_schema_version" in m for m in mismatches_schema)

    # Unsupported schema version returned by synthesizer fails closed.
    def _bad_schema_synth(_report: Any, candidate: SmartScriptManifest) -> SmartScriptManifest:
        candidate.schema_version = "0.1-legacy"
        return candidate

    synth_res = synthesize_repair_candidate(
        detect_pack_drift(pack_dir, check_exit_code=False),
        SmartScriptManifest.from_dict(manifest_data),
        repair_synthesizer=_bad_schema_synth,
        provenance=PROVENANCE_SYNTHETIC,
    )
    assert synth_res.synthesized is False
    assert synth_res.candidate_manifest is None
    assert "unsupported_schema_version" in synth_res.error

    outcome = self_heal_drifted_pack(
        store,
        "epsilon-sha",
        repair_synthesizer=_bad_schema_synth,
        provenance=PROVENANCE_SYNTHETIC,
    )
    assert outcome.promoted is False
    assert outcome.rejected_fail_closed is True
    assert outcome.preserved_last_known_good is True


def test_synthesizer_exception_none_and_invalid_type_fail_closed_both_entrypoints(
    tmp_path: Path,
) -> None:
    def _raises(_report: Any, _candidate: SmartScriptManifest) -> SmartScriptManifest:
        raise RuntimeError("boom-synth")

    def _returns_none(_report: Any, _candidate: SmartScriptManifest) -> Any:
        return None

    def _returns_invalid(_report: Any, _candidate: SmartScriptManifest) -> Any:
        return 12345

    cases = [
        ("raises", _raises, "repair_synthesizer_error"),
        ("none", _returns_none, "returned None"),
        ("invalid", _returns_invalid, "unsupported_repair_synthesizer_return_type"),
    ]
    for label, synth, expected_fragment in cases:
        store = tmp_path / f"store-{label}"
        pack_dir = _write_pack(
            store,
            f"zeta-{label}",
            steps=[_make_shell_step("print('safe')", action="safe")],
        )
        before = _snapshot_pack_bytes(pack_dir)

        heal_out = self_heal_drifted_pack(
            store,
            f"zeta-{label}",
            repair_synthesizer=synth,
            provenance=PROVENANCE_SYNTHETIC,
        )
        assert heal_out.promoted is False
        assert heal_out.rejected_fail_closed is True
        assert heal_out.preserved_last_known_good is True
        assert expected_fragment in heal_out.error
        assert _snapshot_pack_bytes(pack_dir) == before

        recomp_out = recompile_drifted_pack(
            store,
            f"zeta-{label}",
            repair_synthesizer=synth,
            provenance=PROVENANCE_SYNTHETIC,
        )
        assert recomp_out.promoted is False
        assert recomp_out.shadow_parity.passed is False
        assert _snapshot_pack_bytes(pack_dir) == before
        assert not (pack_dir / "v2.py").exists()
        assert not (pack_dir / "v2.manifest.json").exists()


def test_dry_run_verifies_without_promoting_or_mutating_active_pack(tmp_path: Path) -> None:
    store = tmp_path / "store"
    pack_dir = _write_pack(
        store,
        "eta-dry-run",
        steps=[_make_shell_step("print('orig')", action="orig")],
    )
    before = _snapshot_pack_bytes(pack_dir)

    outcome = self_heal_drifted_pack(
        store,
        "eta-dry-run",
        repair_synthesizer=_repair_to_passing_step,
        dry_run=True,
        provenance=PROVENANCE_SYNTHETIC,
    )

    assert outcome.dry_run is True
    assert outcome.shadow_passed is True
    assert outcome.promoted is False
    assert outcome.rejected_fail_closed is False
    assert outcome.preserved_last_known_good is True
    assert outcome.candidate_version == 2
    assert outcome.exit_code == 0

    assert _snapshot_pack_bytes(pack_dir) == before
    assert not (pack_dir / "v2.py").exists()
    assert not (pack_dir / "v2.manifest.json").exists()


def test_auto_recompile_drifted_packs_promotes_only_verified_pack_and_writes_receipts(
    tmp_path: Path,
) -> None:
    store = tmp_path / "store"
    good_dir = _write_pack(
        store,
        "theta-good",
        schema_version="2.0",
        steps=[_make_shell_step("print('good_v1')", action="good_v1")],
        manifest_sha_override="0" * 64,
    )
    bad_dir = _write_pack(
        store,
        "iota-bad",
        schema_version="2.0",
        steps=[_make_shell_step("print('bad_v1')", action="bad_v1")],
        manifest_sha_override="f" * 64,
    )
    bad_before = _snapshot_pack_bytes(bad_dir)

    def _per_pack_synth(report: Any, candidate: SmartScriptManifest) -> SmartScriptManifest:
        if report.skill_id == "theta-good":
            candidate.steps = [_make_shell_step("print('good_v2')", action="good_v2")]
        else:
            candidate.steps = [_make_shell_step("import sys; sys.exit(9)", action="bad_v2")]
        return candidate

    outcomes = auto_recompile_drifted_packs(
        store,
        repair_synthesizer=_per_pack_synth,
        shadow_runner=_subprocess_step_runner,
        provenance=PROVENANCE_SYNTHETIC,
    )
    by_skill = {o.skill_id: o for o in outcomes}

    assert "theta-good" in by_skill
    assert "iota-bad" in by_skill
    assert by_skill["theta-good"].promoted is True
    assert by_skill["theta-good"].candidate_version == 2
    assert by_skill["iota-bad"].promoted is False
    assert by_skill["iota-bad"].shadow_parity.passed is False

    good_active = json.loads((good_dir / "active.json").read_text(encoding="utf-8"))
    assert good_active["active_version"] == 2
    assert _snapshot_pack_bytes(bad_dir) == bad_before
    assert not (bad_dir / "v2.py").exists()

    receipts = _read_receipts(store)
    receipt_skills = {r["skill_id"]: r for r in receipts}
    assert "theta-good" in receipt_skills
    assert "iota-bad" in receipt_skills
    assert receipt_skills["theta-good"]["promoted"] is True
    assert receipt_skills["iota-bad"]["promoted"] is False


def test_schema_normalization_and_step_repair_candidate_deltas(tmp_path: Path) -> None:
    store = tmp_path / "store"
    for legacy_schema in ("1.0", "2.0"):
        skill_id = f"kappa-legacy-{legacy_schema.replace('.', '_')}"
        pack_dir = _write_pack(
            store,
            skill_id,
            schema_version=legacy_schema,
            steps=[_make_shell_step("print('v1')", action="legacy_action")],
        )
        manifest = SmartScriptManifest.from_dict(
            json.loads((pack_dir / "v1.manifest.json").read_text(encoding="utf-8"))
        )
        report = detect_pack_drift(pack_dir, check_exit_code=False)

        result = synthesize_repair_candidate(
            report,
            manifest,
            repair_synthesizer=_repair_to_passing_step,
            provenance=PROVENANCE_SYNTHETIC,
        )

        assert result.synthesized is True
        assert result.schema_normalized is True
        assert result.candidate_manifest is not None
        assert result.candidate_manifest.schema_version == DEFAULT_SCHEMA_VERSION
        assert result.candidate_manifest.manifest_schema_version == DEFAULT_SCHEMA_VERSION
        assert result.candidate_manifest.compiler_abi == DEFAULT_COMPILER_ABI
        assert result.candidate_manifest.version == 2
        assert result.candidate_manifest.parent_version == 1

        # Original manifest is not mutated.
        assert manifest.schema_version == legacy_schema
        assert manifest.version == 1

        assert len(result.step_repairs) == 1
        delta = result.step_repairs[0]
        assert isinstance(delta, StepRepairCandidate)
        assert delta.step_index == 0
        assert delta.original_step["action"] == "legacy_action"
        assert delta.repaired_step["action"] == "repaired_ok"
        assert delta.repair_kind == "synthesizer_repair"
        assert delta.provenance == PROVENANCE_SYNTHETIC
