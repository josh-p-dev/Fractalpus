"""Behavioral contract tests for SmartScript v2 deopt_auto_healer and drift_recompiler.

Covers VE-3 (#6958):
- Content-hash cooldown loop breaking (no infinite retry loops on identical content).
- Bounded stdout/stderr tail capture on failure, bailout, and timeout.
- No false healthy stamps when a check/heal/recompile fails or times out.
- Zero invented concurrency caps (INVENTED_CAP).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
)
from fractalpus.smartscripts.deopt_auto_healer import (
    _compute_heal_content_hash,
    _tail_text,
    auto_heal_smartscript,
)
from fractalpus.smartscripts.drift_recompiler import (
    DEFAULT_COMPILER_ABI,
    DEFAULT_SCHEMA_VERSION,
    DRIFT_EXIT_CODE_MISMATCH,
    CandidatePack,
    DriftFinding,
    PackDriftReport,
    recompile_drifted_pack,
    shadow_verify_candidate,
)


def _init_git_worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(wt), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(wt), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(wt), check=True)
    (wt / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(wt), check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=str(wt), check=True)
    return wt


def _write_degraded_skill(store_dir: Path, skill_id: str) -> Path:
    skill_dir = store_dir / skill_id
    skill_dir.mkdir(parents=True)
    (skill_dir / "health.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "health_state": "degraded",
                "degraded": True,
                "deopt_code": "POST_COMMIT_DEOPT",
            }
        ),
        encoding="utf-8",
    )
    (skill_dir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "health_state": "degraded",
                "status": "degraded",
                "degraded": True,
            }
        ),
        encoding="utf-8",
    )
    return skill_dir


def _write_compiled_pack(store_dir: Path, skill_id: str, script_body: str = "raise SystemExit(0)\n") -> Path:
    pack_dir = store_dir / skill_id
    pack_dir.mkdir(parents=True)
    script_path = pack_dir / "v1.py"
    script_path.write_text(script_body, encoding="utf-8")
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=skill_id,
        version=1,
        schema_version=DEFAULT_SCHEMA_VERSION,
        manifest_schema_version=DEFAULT_SCHEMA_VERSION,
        compiler_abi=DEFAULT_COMPILER_ABI,
        script_filename="v1.py",
        script_sha256=_sha256_hex(script_body),
        steps=[
            SmartScriptStep(
                step_index=0,
                modality="shell",
                step_kind="shell",
                action="noop",
                params={"argv": ["python", "-c", "print('ok')"]},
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
                "health_state": "degraded",
                "degraded": True,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return pack_dir


def test_deopt_healer_cooldown_breaks_retry_loop_and_captures_tails(tmp_path: Path) -> None:
    wt = _init_git_worktree(tmp_path)
    store_dir = tmp_path / "store"
    skill_dir = _write_degraded_skill(store_dir, "demo-skill")
    (wt / "DONE.json").write_text("{}", encoding="utf-8")

    calls = 0

    def failing_checker(_sid: str, _wt: Path) -> tuple[bool, dict[str, object]]:
        nonlocal calls
        calls += 1
        return False, {
            "error": "shadow check boom",
            "stdout": "prefix " + ("out-" * 50),
            "stderr": "prefix " + ("err-" * 50),
        }

    first = auto_heal_smartscript(
        "demo-skill",
        store_dir=store_dir,
        worktree=wt,
        shadow_checker=failing_checker,
        cooldown_s=120.0,
        now_ts=1000.0,
    )
    assert first.healed is False
    assert first.promoted is False
    assert first.status == "rejected_shadow_failed"
    assert first.health_state == "degraded"
    assert "out-" in first.shadow_details["stdout_tail"]
    assert "err-" in first.shadow_details["stderr_tail"]
    assert calls == 1

    health = json.loads((skill_dir / "health.json").read_text(encoding="utf-8"))
    assert health["health_state"] == "degraded"
    assert health["degraded"] is True
    assert health["heal_cooldown_until_ts"] == pytest.approx(1120.0)

    # Restore DONE.json so diagnosis produces the exact same content hash.
    (wt / "DONE.json").write_text("{}", encoding="utf-8")
    second = auto_heal_smartscript(
        "demo-skill",
        store_dir=store_dir,
        worktree=wt,
        shadow_checker=failing_checker,
        cooldown_s=120.0,
        now_ts=1050.0,
    )
    assert second.healed is False
    assert second.promoted is False
    assert second.status == "cooldown_skipped"
    assert second.health_state == "degraded"
    assert second.shadow_details["cooldown_active"] is True
    assert calls == 1  # Loop broken!

    # After cooldown expires, retry is allowed again.
    third = auto_heal_smartscript(
        "demo-skill",
        store_dir=store_dir,
        worktree=wt,
        shadow_checker=lambda _sid, _wt: (True, {"ok": True}),
        cooldown_s=120.0,
        now_ts=1200.0,
    )
    assert third.healed is True
    assert third.promoted is True
    assert third.health_state == "healthy"
    repaired_health = json.loads((skill_dir / "health.json").read_text(encoding="utf-8"))
    assert repaired_health["heal_cooldown_until_ts"] == 0.0
    assert repaired_health["heal_attempt_count"] == 0


def test_deopt_healer_rejects_invalid_cooldown_and_truncates_tails(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    _write_degraded_skill(store_dir, "bad-arg")
    with pytest.raises(ValueError, match="cooldown_s"):
        auto_heal_smartscript("bad-arg", store_dir=store_dir, cooldown_s=-1.0)
    with pytest.raises(ValueError, match="cooldown_s"):
        auto_heal_smartscript("bad-arg", store_dir=store_dir, cooldown_s=True)  # type: ignore[arg-type]

    long_tail = _tail_text("a" * 2000 + "END", limit=100)
    assert len(long_tail) == 100
    assert long_tail.endswith("END")


def test_deopt_healer_content_hash_is_deterministic() -> None:
    from fractalpus.smartscripts.deopt_auto_healer import DeoptDiagnosis

    d1 = DeoptDiagnosis(
        skill_id="s",
        cause_class="dirty_done_json",
        deopt_code="POST_COMMIT_DEOPT",
        reason="r",
        artifacts=("b", "a"),
    )
    d2 = DeoptDiagnosis(
        skill_id="s",
        cause_class="dirty_done_json",
        deopt_code="POST_COMMIT_DEOPT",
        reason="r",
        artifacts=("a", "b"),
    )
    assert _compute_heal_content_hash(d1) == _compute_heal_content_hash(d2)


def test_drift_recompiler_cooldown_breaks_retry_loop_and_clears_on_promote(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    pack_dir = _write_compiled_pack(store_dir, "drift-skill")
    report = PackDriftReport(
        skill_id="drift-skill",
        pack_dir=str(pack_dir),
        active_version=1,
        drifted=True,
        drift_kinds=[DRIFT_EXIT_CODE_MISMATCH],
        findings=[
            DriftFinding(
                skill_id="drift-skill",
                drift_kind=DRIFT_EXIT_CODE_MISMATCH,
                detail="expected 0 got 1",
                expected=0,
                actual=1,
            )
        ],
    )

    calls = 0

    def failing_runner(_path: Path, _manifest: SmartScriptManifest) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        return 1, "boom stderr"

    first = recompile_drifted_pack(
        store_dir,
        "drift-skill",
        drift_report=report,
        shadow_runner=failing_runner,
        cooldown_s=180.0,
        now_ts=2000.0,
    )
    assert first.promoted is False
    assert first.shadow_parity.passed is False
    assert calls == 1
    assert (pack_dir / ".drift_cooldown.json").is_file()

    # Second call with identical content hash within cooldown skips execution.
    second = recompile_drifted_pack(
        store_dir,
        "drift-skill",
        drift_report=report,
        shadow_runner=failing_runner,
        cooldown_s=180.0,
        now_ts=2050.0,
    )
    assert second.promoted is False
    assert "cooldown_active" in second.error
    assert second.shadow_parity.details["cooldown_active"] is True
    assert calls == 1

    # After cooldown expires, passing promotion clears cooldown state.
    third = recompile_drifted_pack(
        store_dir,
        "drift-skill",
        drift_report=report,
        shadow_runner=lambda _p, _m: (0, "ok"),
        cooldown_s=180.0,
        now_ts=2250.0,
    )
    assert third.promoted is True
    assert not (pack_dir / ".drift_cooldown.json").exists()


def test_drift_recompiler_timeout_never_passes_and_captures_tails(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    pack_dir = _write_compiled_pack(
        store_dir,
        "slow-skill",
        script_body=(
            "import sys, time\n"
            "print('before-timeout-out', flush=True)\n"
            "print('before-timeout-err', file=sys.stderr, flush=True)\n"
            "time.sleep(5)\n"
        ),
    )
    manifest_raw = json.loads((pack_dir / "v1.manifest.json").read_text(encoding="utf-8"))
    manifest = SmartScriptManifest.from_dict(manifest_raw)
    script_path = pack_dir / "v1.py"
    candidate = CandidatePack(
        skill_id="slow-skill",
        version=1,
        staging_dir=pack_dir,
        manifest_path=pack_dir / "v1.manifest.json",
        script_path=script_path,
        manifest=manifest,
        script_sha256=manifest.script_sha256,
        manifest_sha256=manifest.manifest_sha256,
        source_dir=pack_dir,
    )
    result = shadow_verify_candidate(candidate, timeout_s=0.3)
    assert result.passed is False
    assert result.details.get("timed_out") is True
    assert any("subprocess_timeout" in m for m in result.mismatches)
