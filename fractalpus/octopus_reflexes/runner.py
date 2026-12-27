"""Unified runner orchestrating all Fractalpus octopus reflex organs.

Pure Python 3.10+ stdlib + internal ``fractalpus.octopus_reflexes.*`` imports only
(``python -I`` compatible).
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

from fractalpus.octopus_reflexes.fast_reflex import (
    FastReflexResult,
    run_fast_edit_reflex,
)
from fractalpus.octopus_reflexes.immune_reflex import (
    ImmuneReflexResult,
    run_failure_immune_reflex,
)
from fractalpus.octopus_reflexes.ledger import (
    emit_organ_receipt,
    summarize_organ_ledger,
)
from fractalpus.octopus_reflexes.paths import repo_path
from fractalpus.octopus_reflexes.proof_reflex import (
    ProofReflexResult,
    run_pre_pr_proof_reflex,
    verify_proof_capsule_bundle,
)

CORE_ORGANS: tuple[str, ...] = (
    "elegance_gate",
    "oss_shield",
    "conformal_gate",
    "holdout_gate",
    "eval_firewall",
    "proof_verifier",
    "proof_carrying_capsules",
    "causal_replay",
    "anti_sandbag_auditor",
)

__all__ = [
    "CORE_ORGANS",
    "OctopusReflexRunner",
    "run_fast_edit_reflex",
    "run_pre_pr_proof_reflex",
    "verify_proof_capsule_bundle",
    "run_failure_immune_reflex",
    "run_full_reflex_suite",
]


class OctopusReflexRunner:
    """Unified facade over fast-edit, pre-PR proof, capsule verify, and immune reflexes."""

    def __init__(
        self,
        repo_root: Path | str,
        *,
        ledger_path: Path | str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.ledger_path = repo_path(self.repo_root, ledger_path or ".ops/capability_ledger.jsonl")

    def run_fast_edit(
        self,
        *,
        changed_files: list[str | Path] | None = None,
        diff_text: str | None = None,
        file_contents: dict[str, str] | None = None,
        execution_id: str | None = None,
    ) -> FastReflexResult:
        """Run the fast edit reflex against this runner's repo and ledger."""
        return run_fast_edit_reflex(
            repo_root=self.repo_root,
            changed_files=changed_files,
            diff_text=diff_text,
            file_contents=file_contents,
            ledger_path=self.ledger_path,
            execution_id=execution_id,
        )

    def run_pre_pr_proof(
        self,
        *,
        changed_files: list[str | Path] | None = None,
        diff_text: str | None = None,
        scores: list[float] | None = None,
        holdout_samples: list[dict[str, Any]] | None = None,
        claims: list[dict[str, Any]] | None = None,
        evidence_artifacts: dict[str, Any] | None = None,
        capsule_out_dir: Path | str | None = None,
        execution_id: str | None = None,
    ) -> ProofReflexResult:
        """Run the pre-PR proof reflex against this runner's repo and ledger."""
        return run_pre_pr_proof_reflex(
            repo_root=self.repo_root,
            changed_files=changed_files,
            diff_text=diff_text,
            scores=scores,
            holdout_samples=holdout_samples,
            claims=claims,
            evidence_artifacts=evidence_artifacts,
            capsule_out_dir=capsule_out_dir,
            ledger_path=self.ledger_path,
            execution_id=execution_id,
        )

    def verify_proof_capsule(
        self,
        *,
        capsule_path: Path | str | None = None,
        capsule_payload: dict[str, Any] | None = None,
        expected_file_sha256: str | None = None,
        execution_id: str | None = None,
    ) -> dict[str, Any]:
        """Check canonical encoding and optionally the original mint receipt."""
        return verify_proof_capsule_bundle(
            capsule_path=repo_path(self.repo_root, capsule_path) if capsule_path is not None else None,
            capsule_payload=capsule_payload,
            expected_file_sha256=expected_file_sha256,
            ledger_path=self.ledger_path,
            execution_id=execution_id,
        )

    def run_failure_immune(
        self,
        *,
        failure_source: str,
        command: str | None = None,
        exit_code: int = 1,
        stdout: str = "",
        stderr: str = "",
        changed_files: list[str | Path] | None = None,
        trace_events: list[dict[str, Any]] | None = None,
        replay_out_dir: Path | str | None = None,
        execution_id: str | None = None,
    ) -> ImmuneReflexResult:
        """Run the failure immune reflex against this runner's repo and ledger."""
        return run_failure_immune_reflex(
            repo_root=self.repo_root,
            failure_source=failure_source,
            command=command,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            changed_files=changed_files,
            trace_events=trace_events,
            replay_out_dir=replay_out_dir,
            ledger_path=self.ledger_path,
            execution_id=execution_id,
        )

    def run_full_suite(
        self,
        *,
        changed_files: list[str | Path] | None = None,
        diff_text: str | None = None,
        file_contents: dict[str, str] | None = None,
        scores: list[float] | None = None,
        holdout_samples: list[dict[str, Any]] | None = None,
        claims: list[dict[str, Any]] | None = None,
        evidence_artifacts: dict[str, Any] | None = None,
        capsule_out_dir: Path | str | None = None,
        failure_source: str | None = None,
        failure_command: str | None = None,
        failure_exit_code: int = 1,
        failure_stdout: str = "",
        failure_stderr: str = "",
        trace_events: list[dict[str, Any]] | None = None,
        replay_out_dir: Path | str | None = None,
        execution_id: str | None = None,
    ) -> dict[str, Any]:
        """Run fast-edit, pre-PR proof, and optional failure-immune reflexes under one execution ID."""
        t0 = time.perf_counter()
        exec_id = execution_id or uuid.uuid4().hex

        fast_res = self.run_fast_edit(
            changed_files=changed_files,
            diff_text=diff_text,
            file_contents=file_contents,
            execution_id=exec_id,
        )
        proof_res = self.run_pre_pr_proof(
            changed_files=changed_files,
            diff_text=diff_text,
            scores=scores,
            holdout_samples=holdout_samples,
            claims=claims,
            evidence_artifacts=evidence_artifacts,
            capsule_out_dir=capsule_out_dir,
            execution_id=exec_id,
        )

        immune_res: ImmuneReflexResult | None = None
        if failure_source or failure_stderr or failure_stdout:
            resolved_source = failure_source or "full_suite_failure"
            immune_res = self.run_failure_immune(
                failure_source=resolved_source,
                command=failure_command,
                exit_code=failure_exit_code,
                stdout=failure_stdout,
                stderr=failure_stderr,
                changed_files=changed_files,
                trace_events=trace_events,
                replay_out_dir=replay_out_dir,
                execution_id=exec_id,
            )

        passed = bool(fast_res.passed and proof_res.passed)
        blocked = bool(fast_res.blocked or not proof_res.passed)
        measured_chars = (
            sum(len(t) for t in (file_contents or {}).values())
            + len(diff_text or "")
            + len(failure_stdout)
            + len(failure_stderr)
        )
        runner_delta: dict[str, Any] = {
            "changed": True,
            "receipt_id": f"{exec_id}:runner",
            "passed": passed,
            "blocked": blocked,
            "fast_passed": bool(fast_res.passed),
            "proof_passed": bool(proof_res.passed),
            "immune_captured": bool(immune_res is not None and immune_res.captured),
            "provenance": "live_execution",
        }
        if blocked:
            runner_delta["decision_changed"] = True
        emit_organ_receipt(
            self.ledger_path,
            organ="fractalpus.octopus_reflexes.runner",
            execution_id=exec_id,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            effective=True,
            tokens_saved_est=max(0, measured_chars // 4),
            consumer_id="octopus_reflexes.suite_consumer",
            activation_mechanism="suite:fractalpus.octopus_reflexes.runner",
            behavioral_delta=runner_delta,
            detail={
                "passed": passed,
                "blocked": blocked,
                "fast_passed": bool(fast_res.passed),
                "proof_passed": bool(proof_res.passed),
                "immune_captured": bool(immune_res is not None and immune_res.captured),
            },
        )

        ledger_summary = summarize_organ_ledger(self.ledger_path)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        return {
            "passed": passed,
            "blocked": blocked,
            "execution_id": exec_id,
            "elapsed_ms": elapsed_ms,
            "fast_reflex": fast_res.to_dict(),
            "proof_reflex": proof_res.to_dict(),
            "immune_reflex": immune_res.to_dict() if immune_res is not None else None,
            "ledger_path": str(self.ledger_path),
            "ledger_summary": ledger_summary,
            "organs_active": sorted(ledger_summary.keys()),
        }


def run_full_reflex_suite(
    *,
    repo_root: Path | str,
    ledger_path: Path | str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Convenience entry point to execute :meth:`OctopusReflexRunner.run_full_suite`."""
    runner = OctopusReflexRunner(repo_root, ledger_path=ledger_path)
    return runner.run_full_suite(**kwargs)
