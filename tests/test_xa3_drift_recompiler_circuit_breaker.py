"""Tests for XA-3 (#7359): Persistent circuit breaker and exponential backoff in drift_recompiler."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
)
from fractalpus.smartscripts.drift_recompiler import (
    _DRIFT_COOLDOWN_FILENAME,
    DRIFT_EXIT_CODE_MISMATCH,
    DRIFT_MISSING_TARGET_SYMBOL,
    DriftFinding,
    PackDriftReport,
    recompile_drifted_pack,
)


def _write_minimal_pack(store_dir: Path, skill_id: str, *, workflow_name: str = "demo pack") -> Path:
    pack_dir = store_dir / skill_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    script_text = "import sys\nsys.exit(0)\n"
    script_path = pack_dir / "v1.py"
    script_path.write_text(script_text, encoding="utf-8")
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
                step_kind="cli_command",
                modality="cli",
                action="python -c print('ok')",
                params={"command": ["python", "-c", "print('ok')"]},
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


def _make_report(pack_dir: Path, skill_id: str, drift_kind: str) -> PackDriftReport:
    return PackDriftReport(
        skill_id=skill_id,
        pack_dir=str(pack_dir),
        active_version=1,
        drifted=True,
        drift_kinds=[drift_kind],
        findings=[
            DriftFinding(
                skill_id=skill_id,
                drift_kind=drift_kind,
                detail=f"synthetic {drift_kind}",
            )
        ],
        manifest_path=str(pack_dir / "v1.manifest.json"),
        script_path=str(pack_dir / "v1.py"),
    )


def _read_cooldown(pack_dir: Path) -> dict:
    return json.loads((pack_dir / _DRIFT_COOLDOWN_FILENAME).read_text(encoding="utf-8"))


def test_exponential_backoff_bounded_by_max_cooldown(tmp_path: Path) -> None:
    skill_id = "backoff-pack"
    pack_dir = _write_minimal_pack(tmp_path, skill_id)
    report = _make_report(pack_dir, skill_id, DRIFT_EXIT_CODE_MISMATCH)

    def fail_runner(_path: Path, _manifest: SmartScriptManifest) -> int:
        return 1

    # Attempt 1: effective = 100
    t = 1000.0
    o1 = recompile_drifted_pack(
        tmp_path,
        skill_id,
        drift_report=report,
        shadow_runner=fail_runner,
        cooldown_s=100.0,
        max_cooldown_s=350.0,
        now_ts=t,
    )
    assert not o1.promoted
    cd1 = _read_cooldown(pack_dir)
    assert cd1["attempt_count"] == 1
    assert cd1["effective_cooldown_s"] == 100.0
    assert cd1["cooldown_until_ts"] == t + 100.0
    assert cd1["circuit_open"] is False

    # Attempt 2 (after cooldown elapses): effective = 200
    t2 = cd1["cooldown_until_ts"] + 1.0
    o2 = recompile_drifted_pack(
        tmp_path,
        skill_id,
        drift_report=report,
        shadow_runner=fail_runner,
        cooldown_s=100.0,
        max_cooldown_s=350.0,
        now_ts=t2,
    )
    assert not o2.promoted
    cd2 = _read_cooldown(pack_dir)
    assert cd2["attempt_count"] == 2
    assert cd2["effective_cooldown_s"] == 200.0
    assert cd2["effective_cooldown_s"] > cd1["effective_cooldown_s"]
    assert cd2["cooldown_until_ts"] == t2 + 200.0

    # Attempt 3 (after cooldown elapses): raw 400 capped by max_cooldown_s=350
    t3 = cd2["cooldown_until_ts"] + 1.0
    o3 = recompile_drifted_pack(
        tmp_path,
        skill_id,
        drift_report=report,
        shadow_runner=fail_runner,
        cooldown_s=100.0,
        max_cooldown_s=350.0,
        now_ts=t3,
    )
    assert not o3.promoted
    cd3 = _read_cooldown(pack_dir)
    assert cd3["attempt_count"] == 3
    assert cd3["effective_cooldown_s"] == 350.0
    assert cd3["effective_cooldown_s"] > cd2["effective_cooldown_s"]
    assert cd3["circuit_open"] is False


def test_missing_target_symbol_trips_persistent_circuit_breaker(tmp_path: Path) -> None:
    skill_id = "missing-symbol-pack"
    pack_dir = _write_minimal_pack(tmp_path, skill_id)
    report = _make_report(pack_dir, skill_id, DRIFT_MISSING_TARGET_SYMBOL)

    calls = 0

    def fail_runner(_path: Path, _manifest: SmartScriptManifest) -> int:
        nonlocal calls
        calls += 1
        return 2

    t = 2000.0
    for expected_attempt in (1, 2, 3):
        outcome = recompile_drifted_pack(
            tmp_path,
            skill_id,
            drift_report=report,
            shadow_runner=fail_runner,
            cooldown_s=60.0,
            max_cooldown_s=1000.0,
            circuit_breaker_threshold=3,
            now_ts=t,
        )
        assert not outcome.promoted
        cd = _read_cooldown(pack_dir)
        assert cd["attempt_count"] == expected_attempt
        assert cd["drift_kinds"] == [DRIFT_MISSING_TARGET_SYMBOL]
        if expected_attempt < 3:
            assert cd["circuit_open"] is False
        else:
            assert cd["circuit_open"] is True
            assert DRIFT_MISSING_TARGET_SYMBOL in cd["circuit_reason"]
        t = cd["cooldown_until_ts"] + 10.0

    assert calls == 3

    # Even far past cooldown_until_ts, circuit_open skips recompilation without calling runner.
    skipped = recompile_drifted_pack(
        tmp_path,
        skill_id,
        drift_report=report,
        shadow_runner=fail_runner,
        cooldown_s=60.0,
        max_cooldown_s=1000.0,
        circuit_breaker_threshold=3,
        now_ts=t + 100_000.0,
    )
    assert calls == 3
    assert not skipped.promoted
    assert "circuit_breaker_open" in skipped.error
    assert DRIFT_MISSING_TARGET_SYMBOL in skipped.error
    assert "circuit_breaker_open" in skipped.shadow_parity.mismatches
    assert skipped.shadow_parity.details["circuit_open"] is True
    assert skipped.shadow_parity.details["attempt_count"] == 3
    assert skipped.shadow_parity.details["drift_kinds"] == [DRIFT_MISSING_TARGET_SYMBOL]


def test_content_hash_change_resets_circuit_and_success_clears_cooldown(tmp_path: Path) -> None:
    skill_id = "reset-pack"
    pack_dir = _write_minimal_pack(tmp_path, skill_id, workflow_name="v1")
    report = _make_report(pack_dir, skill_id, DRIFT_MISSING_TARGET_SYMBOL)

    def fail_runner(_path: Path, _manifest: SmartScriptManifest) -> int:
        return 1

    # Trip circuit breaker in 2 attempts.
    t = 5000.0
    recompile_drifted_pack(
        tmp_path,
        skill_id,
        drift_report=report,
        shadow_runner=fail_runner,
        cooldown_s=10.0,
        circuit_breaker_threshold=2,
        now_ts=t,
    )
    t = _read_cooldown(pack_dir)["cooldown_until_ts"] + 1.0
    recompile_drifted_pack(
        tmp_path,
        skill_id,
        drift_report=report,
        shadow_runner=fail_runner,
        cooldown_s=10.0,
        circuit_breaker_threshold=2,
        now_ts=t,
    )
    assert _read_cooldown(pack_dir)["circuit_open"] is True

    # Mutate pack content so content_hash changes.
    _write_minimal_pack(tmp_path, skill_id, workflow_name="v2-fixed")
    # Failing once on new hash resets attempt_count to 1 and circuit_open to False.
    t += 50.0
    recompile_drifted_pack(
        tmp_path,
        skill_id,
        drift_report=report,
        shadow_runner=fail_runner,
        cooldown_s=10.0,
        circuit_breaker_threshold=2,
        now_ts=t,
    )
    cd_reset = _read_cooldown(pack_dir)
    assert cd_reset["attempt_count"] == 1
    assert cd_reset["circuit_open"] is False
    assert cd_reset["circuit_reason"] == ""

    # Successful recompile after cooldown elapses clears .drift_cooldown.json.
    def pass_runner(_path: Path, _manifest: SmartScriptManifest) -> int:
        return 0

    t = cd_reset["cooldown_until_ts"] + 1.0
    ok = recompile_drifted_pack(
        tmp_path,
        skill_id,
        drift_report=report,
        shadow_runner=pass_runner,
        cooldown_s=10.0,
        circuit_breaker_threshold=2,
        now_ts=t,
    )
    assert ok.promoted is True
    assert not (pack_dir / _DRIFT_COOLDOWN_FILENAME).exists()
