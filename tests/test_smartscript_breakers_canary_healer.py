"""Behavioral resilience tests for SmartScript breakers, canary, and healer.

Covers:
1. Circuit-breaker recovery transitions (`breakers.py`):
   - half_open -> open failure resets `half_open_successes`
   - demote clears `opened_at_s` and `half_open_successes`
   - `probe_indexless_merge_tree` timeout resilience returns structured timeout dict
2. Canary timeout & rate-consistency resilience (`canary.py`):
   - `validate_canary_pass_gate` rejects contradictory `pass_rate + error_rate > 1.0`
   - `SmartScriptCanary.probe_and_heal_skill` handles `subprocess.TimeoutExpired` / `OSError`
     during preview without crashing
3. Healer zero false healthy stamps & CPU-load timeout resilience (`healer.py`):
   - `_extract_help_flags_for_argv` accepts configurable `timeout_s` with finite/positive guard
   - `SelfHealingEngine.heal_and_resume` refuses to stamp healthy when only skipped or failed
     optional steps executed
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.breakers import (
    CircuitBreakerPolicy,
    SmartScriptCircuitBreaker,
    probe_indexless_merge_tree,
)
from fractalpus.smartscripts.canary import SmartScriptCanary, validate_canary_pass_gate
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    mint_patched_version,
)
from fractalpus.smartscripts.healer import (
    SelfHealingEngine,
    StepFailureContext,
    _extract_help_flags_for_argv,
)


def _make_minimal_manifest(tmp_path: Path, skill_id: str = "resilience-probe") -> tuple[SmartScriptManifest, Path, Path]:
    store_dir = tmp_path / ".ops" / "smartscripts"
    step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="shell",
        action="run_probe",
        params={"argv": ["python", "-c", "print('ok')"]},
        timeout_s=10.0,
        retry_max=0,
        retry_backoff_s=0.0,
    )
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name="resilience-probe",
        version=1,
        steps=[step],
    )
    saved_manifest, script_path, manifest_path = mint_patched_version(
        manifest,
        [step],
        out_dir=store_dir,
        heal_reason="test_seed",
        heal_patch={},
    )
    return saved_manifest, script_path, manifest_path


class TestBreakerRecoveryTransitions:
    def test_half_open_failure_resets_half_open_successes(self) -> None:
        policy = CircuitBreakerPolicy(
            failure_threshold=1,
            cooldown_s=10.0,
            half_open_success_threshold=2,
            demotion_open_cycles=3,
        )
        cb = SmartScriptCircuitBreaker("skill-a", policy=policy)

        cb.record_failure("boom", now_s=100.0)
        assert cb.state == "open"

        allowed, reason = cb.allow_execution(now_s=115.0)
        assert allowed is True
        assert reason == "half_open_probe"
        assert cb.state == "half_open"

        # One partial probe success before failure.
        cb.record_success(now_s=116.0)
        assert cb.state == "half_open"
        assert cb.half_open_successes == 1

        # Failure transitions back to open and must clear stale probe successes.
        cb.record_failure("probe_failed", now_s=117.0)
        assert cb.state == "open"
        assert cb.half_open_successes == 0
        assert cb.snapshot()["half_open_successes"] == 0

    def test_demote_clears_opened_at_and_half_open_successes(self) -> None:
        policy = CircuitBreakerPolicy(
            failure_threshold=1,
            cooldown_s=10.0,
            half_open_success_threshold=2,
            demotion_open_cycles=5,
        )
        cb = SmartScriptCircuitBreaker("skill-b", policy=policy)
        cb.record_failure("err", now_s=100.0)
        cb.allow_execution(now_s=120.0)
        cb.record_success(now_s=121.0)
        assert cb.half_open_successes == 1
        assert cb.opened_at_s is not None

        cb.demote("manual_demote", now_s=122.0)
        assert cb.state == "demoted"
        assert cb.opened_at_s is None
        assert cb.half_open_successes == 0

    def test_probe_indexless_merge_tree_timeout_returns_structured_dict(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def _fake_run(*args: Any, **kwargs: Any) -> Any:
            assert kwargs.get("timeout") == pytest.approx(2.5)
            raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])

        monkeypatch.setattr(subprocess, "run", _fake_run)
        result = probe_indexless_merge_tree(tmp_path, "main", "feat/x", timeout_s=2.5)
        assert result["ok"] is False
        assert result["has_conflict"] is False
        assert result["returncode"] == 124
        assert result["mode"] == "timeout"


class TestCanaryResilience:
    def test_validate_canary_pass_gate_rejects_contradictory_rates(self) -> None:
        ok, reason = validate_canary_pass_gate(
            {"samples": 10, "pass_rate": 0.9, "error_rate": 0.2},
            min_samples=1,
            min_pass_rate=0.5,
            max_error_rate=0.5,
        )
        assert ok is False
        assert reason == "inconsistent_rates:pass_rate+error_rate>1.0"

    def test_validate_canary_pass_gate_accepts_consistent_rates(self) -> None:
        ok, reason = validate_canary_pass_gate(
            {"samples": 10, "pass_rate": 0.8, "error_rate": 0.2},
            min_samples=1,
            min_pass_rate=0.5,
            max_error_rate=0.5,
        )
        assert ok is True
        assert reason == "ok"

    def test_canary_handles_preview_timeout_without_crashing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        manifest, _, _ = _make_minimal_manifest(tmp_path, skill_id="canary-timeout-skill")
        store_dir = tmp_path / ".ops" / "smartscripts"
        sdir = store_dir / manifest.skill_id
        (sdir / "health.json").write_text(
            json.dumps({"skill_id": manifest.skill_id, "health_state": "degraded", "degraded": True}),
            encoding="utf-8",
        )

        from fractalpus.smartscripts.runtime import SmartScriptRuntime

        def _timeout_run(self: SmartScriptRuntime, *args: Any, **kwargs: Any) -> Any:
            raise subprocess.TimeoutExpired(cmd=["canary-probe"], timeout=10.0)

        monkeypatch.setattr(SmartScriptRuntime, "run", _timeout_run)
        canary = SmartScriptCanary(repo_root=tmp_path, store_dir=store_dir)
        report = canary.probe_and_heal_skill(manifest.skill_id, heal=True, known_subcommands=set())
        assert report.recovered is False
        assert report.dry_run_passed is False
        assert "TimeoutExpired" in report.error


class TestHealerResilience:
    def test_extract_help_flags_uses_configurable_timeout(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen_timeouts: list[float] = []

        def _fake_run(*args: Any, **kwargs: Any) -> Any:
            seen_timeouts.append(float(kwargs["timeout"]))
            return subprocess.CompletedProcess(args=args[0], returncode=0, stdout="--help --verbose\n", stderr="")

        monkeypatch.setattr(subprocess, "run", _fake_run)
        flags = _extract_help_flags_for_argv(["git", "status"], cwd=tmp_path, timeout_s=22.0)
        assert "--help" in flags
        assert "--verbose" in flags
        assert seen_timeouts == [22.0]

    def test_heal_and_resume_refuses_healthy_stamp_when_only_optional_failed_step_ran(
        self,
        tmp_path: Path,
    ) -> None:
        store_dir = tmp_path / ".ops" / "smartscripts"
        step = SmartScriptStep(
            step_index=0,
            step_kind="shell",
            modality="shell",
            action="optional_step",
            params={"argv": ["python", "-c", "import sys; sys.exit(1)"]},
            optional=True,
            timeout_s=10.0,
        )
        manifest = SmartScriptManifest(
            skill_id="no-false-healthy",
            workflow_name="no-false-healthy",
            version=1,
            steps=[step],
        )
        saved_manifest, _, _ = mint_patched_version(
            manifest,
            [step],
            out_dir=store_dir,
            heal_reason="test_seed",
            heal_patch={},
        )

        from fractalpus.smartscripts.runtime import SmartScriptRuntime

        class _StubRuntime(SmartScriptRuntime):
            def execute_step(self, step: Any, resolved_params: Any, context: Any, **kwargs: Any) -> dict[str, Any]:
                return {
                    "step_index": step.step_index,
                    "succeeded": False,
                    "skipped": False,
                    "exit_code": 1,
                    "baseline_tokens": 5,
                    "tokens_used": 0,
                    "outputs": {},
                }

        runtime = _StubRuntime(store_dir=store_dir)
        engine = SelfHealingEngine()
        ctx = StepFailureContext(
            skill_id=saved_manifest.skill_id,
            version=1,
            failed_step_index=0,
            failed_step=saved_manifest.steps[0],
            resolved_params=saved_manifest.steps[0].params,
            inputs={},
            prior_step_outputs=[],
            exit_code=124,
            error_message="timed out",
            jit_root=tmp_path,
        )
        result = engine.heal_and_resume(runtime, saved_manifest, ctx, {})
        assert result.healed is False
        assert result.error_message == "no_live_steps_executed"
