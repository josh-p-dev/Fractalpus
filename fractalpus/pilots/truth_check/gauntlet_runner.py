"""Fail-closed 3-stage Truth-Check Gauntlet Runner (SWB-02 #3477).

Orchestrates three independent, fail-closed verification stages on any PR,
branch, or deliverable:

1. **Blind-Witness Audit** (reusing ``fractalpus.eval.blind_witness_grader``):
   enforces S0 information isolation (hiding builder prose, PR bodies, commit
   messages, rationalizations, and candidate diffs) and checks grounded spec
   requirements against observed behavioral evidence.
2. **Real Execution Smoke / Ghost Hands Proof**: runs a real subprocess smoke
   command with a strict timeout and/or verifies a Ghost Hands (CUL) receipt.
   ZERO fake pass on timeout, non-zero exit, proxy mode, or missing proof.
3. **DeliverableQAGate Full-Content Grounding** (reusing
   ``fractalpus.quality.deliverable_qa_gate``): validates full-content readback
   attestation, SHA-256 binding, factual grounding, and inner receipt signature.

Emits a SHA-256-bound ``TruthCheckReceiptV1`` tied to exact ``repo_root``,
``head_sha``, ``artifact_sha256``, and signed per-stage receipts.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import time
from typing import Any

from fractalpus.eval.blind_witness_grader import (
    IsolationViolationError,
    JudgeFn,
    build_isolated_witness_envelope,
    grade_blind_witness,
)
from fractalpus.quality.deliverable_qa_gate import (
    DeliverableQAReceiptV1,
    _canonical_receipt_digest,
    _check_real_actuation,
    verify_deliverable_qa,
    verify_receipt_signature,
    write_deliverable_qa_receipt,
)

REQUIRED_STAGES: tuple[str, ...] = (
    "blind_witness_audit",
    "real_execution_smoke",
    "deliverable_qa_gate",
)

DEFAULT_SMOKE_TIMEOUT_S = 30.0
_OUTPUT_TAIL_CHARS = 1200


@dataclass
class StageReceipt:
    """Signed fail-closed receipt for a single Truth-Check gauntlet stage."""

    stage: str
    ok: bool
    provenance: str
    errors: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: int = 0
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.receipt_sha256:
            self.receipt_sha256 = _canonical_receipt_digest(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "ok": bool(self.ok),
            "provenance": self.provenance,
            "errors": list(self.errors),
            "details": dict(self.details),
            "elapsed_ms": int(self.elapsed_ms),
            "receipt_sha256": self.receipt_sha256,
        }


@dataclass
class TruthCheckReceiptV1:
    """Signed SHA-256-bound 3-stage Truth-Check gauntlet receipt."""

    ok: bool
    repo_root: str
    head_sha: str
    artifact_path: str
    artifact_sha256: str | None
    kind: str
    stages: dict[str, dict[str, Any]] = field(default_factory=dict)
    stage_receipt_digests: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    schema_version: str = "TruthCheckReceiptV1"
    timestamp_utc: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.receipt_sha256:
            self.receipt_sha256 = _canonical_receipt_digest(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": bool(self.ok),
            "repo_root": self.repo_root,
            "head_sha": self.head_sha,
            "artifact_path": self.artifact_path,
            "artifact_sha256": self.artifact_sha256,
            "kind": self.kind,
            "stages": dict(self.stages),
            "stage_receipt_digests": dict(self.stage_receipt_digests),
            "errors": list(self.errors),
            "timestamp_utc": self.timestamp_utc,
            "receipt_sha256": self.receipt_sha256,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _compute_artifact_sha256(artifact: Path) -> str | None:
    if artifact.is_file():
        return _sha256_bytes(artifact.read_bytes())
    if artifact.is_dir():
        digest = hashlib.sha256()
        files = sorted(
            (p for p in artifact.rglob("*") if p.is_file()),
            key=lambda p: p.relative_to(artifact).as_posix(),
        )
        if not files:
            return None
        for f in files:
            rel = f.relative_to(artifact).as_posix().encode("utf-8")
            digest.update(rel)
            digest.update(b"\0")
            digest.update(_sha256_bytes(f.read_bytes()).encode("ascii"))
            digest.update(b"\n")
        return digest.hexdigest()
    return None


def _resolve_git_head_sha(repo_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            if sha:
                return sha
    except Exception:  # noqa: BLE001
        pass
    return ""


def _tail_text(text: str | None, limit: int = _OUTPUT_TAIL_CHARS) -> str:
    raw = text or ""
    if len(raw) <= limit:
        return raw
    return raw[-limit:]


def _emit_ledger_best_effort(ok: bool, errors: Sequence[str], head_sha: str) -> None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            "fractalpus.pilots.truth_check.gauntlet_runner",
            phase="truth_check_gauntlet",
            invoked=True,
            effective=bool(ok),
            provenance="live_execution",
            decision_contract={"contract": "truth_check_gauntlet.v1"},
            decision_effect={
                "state": "approved" if ok else "rejected",
                "error_count": len(errors),
                "head_sha": head_sha,
            },
            detail={"ok": ok, "error_count": len(errors)},
            ops_dir=os.environ.get("FRACTALPUS_OPS_DIR") or None,
        )
    except Exception:  # noqa: BLE001
        pass


def _run_stage_1_blind_witness(
    *,
    spec: Mapping[str, Any] | str | None,
    evidence: Mapping[str, Any] | None,
    strict_isolation: bool,
    blind_witness_judge: JudgeFn | None,
) -> StageReceipt:
    t0 = time.monotonic()
    errors: list[str] = []
    details: dict[str, Any] = {}

    if spec is None:
        errors.append("MISSING_BLIND_WITNESS_SPEC")
    if evidence is None or not isinstance(evidence, Mapping):
        errors.append("MISSING_BLIND_WITNESS_EVIDENCE")

    if errors:
        return StageReceipt(
            stage="blind_witness_audit",
            ok=False,
            provenance="s0_fail_closed",
            errors=errors,
            details=details,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )

    assert spec is not None and evidence is not None
    try:
        envelope = build_isolated_witness_envelope(
            spec,
            evidence,
            strict_reject=strict_isolation,
        )
    except IsolationViolationError as exc:
        return StageReceipt(
            stage="blind_witness_audit",
            ok=False,
            provenance="s0_isolation_violation",
            errors=["ISOLATION_VIOLATION"],
            details={"message": str(exc)},
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )

    details["expectation_digest"] = envelope.expectation_digest
    details["evidence_digest"] = envelope.evidence_digest
    details["envelope_digest"] = envelope.envelope_digest
    details["rejected_fields"] = list(envelope.rejected_fields)
    details["stripped_praise_lines"] = envelope.stripped_praise_lines

    reqs = envelope.original_spec.get("requirements") or ()
    acc = envelope.original_spec.get("acceptance_criteria") or ()
    if not reqs and not acc:
        errors.append("UNGROUNDED_EMPTY_SPEC")

    ev_outputs = envelope.raw_observed_evidence.get("test_outputs") or ()
    ev_traces = envelope.raw_observed_evidence.get("behavioral_traces") or ()
    ev_codes = envelope.raw_observed_evidence.get("exit_codes") or {}
    if not ev_outputs and not ev_traces and not ev_codes:
        errors.append("MISSING_BLIND_WITNESS_EVIDENCE")

    nonzero_codes = {k: v for k, v in ev_codes.items() if int(v) != 0}
    if nonzero_codes:
        errors.append("NON_ZERO_EVIDENCE_EXIT_CODE")
        details["nonzero_exit_codes"] = nonzero_codes

    provenance = "s0_deterministic"
    if not errors and blind_witness_judge is not None:
        provenance = "blind_witness_judge"
        verdict = grade_blind_witness(
            {
                "spec": envelope.original_spec,
                "evidence": envelope.raw_observed_evidence,
            },
            judge_fn=blind_witness_judge,
        )
        details["judge_decision"] = verdict.get("decision")
        details["judge_reason"] = verdict.get("reason")
        details["judge_verdict"] = verdict.get("judge_verdict")
        details["verdict_digest"] = verdict.get("receipt_digest")
        decision = verdict.get("decision")
        if decision == "escalate":
            errors.append("BLIND_WITNESS_ESCALATED")
        elif decision != "act":
            errors.append("BLIND_WITNESS_REJECTED")
    elif blind_witness_judge is not None:
        provenance = "blind_witness_judge_skipped_s0_fail"

    return StageReceipt(
        stage="blind_witness_audit",
        ok=len(errors) == 0,
        provenance=provenance,
        errors=list(dict.fromkeys(errors)),
        details=details,
        elapsed_ms=int((time.monotonic() - t0) * 1000),
    )


def _run_smoke_command(
    *,
    smoke_command: Sequence[str] | str,
    repo_root: Path,
    timeout_s: float,
) -> tuple[dict[str, Any], list[str]]:
    errors: list[str] = []
    if isinstance(smoke_command, str):
        cmd_str = smoke_command.strip()
        if not cmd_str:
            return {"error": "EMPTY_SMOKE_COMMAND"}, ["EMPTY_SMOKE_COMMAND"]
        cmd_args: list[str] | str = shlex.split(cmd_str, posix=(os.name != "nt"))
        display_cmd = cmd_str
    else:
        cmd_args = [str(part) for part in smoke_command]
        if not cmd_args:
            return {"error": "EMPTY_SMOKE_COMMAND"}, ["EMPTY_SMOKE_COMMAND"]
        display_cmd = " ".join(cmd_args)

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd_args,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        out_txt = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err_txt = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return {
            "command": display_cmd,
            "timed_out": True,
            "timeout_s": timeout_s,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
            "stdout_tail": _tail_text(out_txt),
            "stderr_tail": _tail_text(err_txt),
        }, ["SMOKE_COMMAND_TIMEOUT"]
    except (OSError, ValueError) as exc:
        return {
            "command": display_cmd,
            "execution_error": f"{type(exc).__name__}: {exc}",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }, ["SMOKE_COMMAND_EXECUTION_ERROR"]

    stdout_txt = proc.stdout or ""
    stderr_txt = proc.stderr or ""
    if proc.returncode != 0:
        errors.append("SMOKE_COMMAND_NON_ZERO_EXIT")

    return {
        "command": display_cmd,
        "exit_code": int(proc.returncode),
        "timed_out": False,
        "timeout_s": timeout_s,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "stdout_sha256": _sha256_bytes(stdout_txt.encode("utf-8")),
        "stderr_sha256": _sha256_bytes(stderr_txt.encode("utf-8")),
        "stdout_tail": _tail_text(stdout_txt),
        "stderr_tail": _tail_text(stderr_txt),
    }, errors


def _run_stage_2_real_execution(
    *,
    kind: str,
    repo_root: Path,
    smoke_command: Sequence[str] | str | None,
    smoke_timeout_s: float,
    cul_receipt_path: str | Path | None,
    cul_receipt: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> StageReceipt:
    t0 = time.monotonic()
    errors: list[str] = []
    details: dict[str, Any] = {}
    has_smoke = smoke_command is not None
    has_cul = cul_receipt_path is not None or cul_receipt is not None

    if not has_smoke and not has_cul:
        return StageReceipt(
            stage="real_execution_smoke",
            ok=False,
            provenance="missing_proof_fail_closed",
            errors=["MISSING_EXECUTION_PROOF"],
            details={"smoke_provided": False, "cul_receipt_provided": False},
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )

    provenance_parts: list[str] = []
    if has_smoke and smoke_command is not None:
        smoke_detail, smoke_errors = _run_smoke_command(
            smoke_command=smoke_command,
            repo_root=repo_root,
            timeout_s=smoke_timeout_s,
        )
        details["smoke"] = smoke_detail
        errors.extend(smoke_errors)
        provenance_parts.append("subprocess_smoke")

    if has_cul:
        actuation_detail, actuation_errors = _check_real_actuation(
            kind=kind,
            content_text="",
            cul_receipt_path=cul_receipt_path,
            cul_receipt=cul_receipt,
        )
        details["ghost_hands_actuation"] = actuation_detail
        errors.extend(actuation_errors)
        provenance_parts.append("ghost_hands_receipt")

    return StageReceipt(
        stage="real_execution_smoke",
        ok=len(errors) == 0,
        provenance="+".join(provenance_parts),
        errors=list(dict.fromkeys(errors)),
        details=details,
        elapsed_ms=int((time.monotonic() - t0) * 1000),
    )


def _run_stage_3_deliverable_qa(
    *,
    kind: str,
    artifact_path: Path,
    source_path: str | Path | None,
    source_text: str | None,
    cul_receipt_path: str | Path | None,
    cul_receipt: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    readback_attestation: Mapping[str, Any] | None,
    readback_attestation_path: str | Path | None,
    attested_sha256: str | None,
    reviewer: str | None,
    author: str | None,
    audio_path: str | Path | None,
    synth_manifest_path: str | Path | None,
    deterministic_only: bool,
    jev_evaluator: Callable[[Mapping[str, Any], Sequence[Mapping[str, Any]]], Any] | None,
    deliverable_qa_out_path: str | Path | None,
) -> tuple[StageReceipt, DeliverableQAReceiptV1 | None]:
    t0 = time.monotonic()
    if not artifact_path.exists():
        return (
            StageReceipt(
                stage="deliverable_qa_gate",
                ok=False,
                provenance="missing_artifact_fail_closed",
                errors=["ARTIFACT_NOT_FOUND"],
                details={"artifact_path": str(artifact_path)},
                elapsed_ms=int((time.monotonic() - t0) * 1000),
            ),
            None,
        )

    qa_receipt = verify_deliverable_qa(
        kind=kind,
        artifact_path=artifact_path,
        source_path=source_path,
        source_text=source_text,
        cul_receipt_path=cul_receipt_path,
        cul_receipt=cul_receipt,
        readback_attestation=readback_attestation,
        readback_attestation_path=readback_attestation_path,
        attested_sha256=attested_sha256,
        reviewer=reviewer,
        author=author,
        audio_path=audio_path,
        synth_manifest_path=synth_manifest_path,
        deterministic_only=deterministic_only,
        jev_evaluator=jev_evaluator,
    )
    if deliverable_qa_out_path is not None:
        write_deliverable_qa_receipt(qa_receipt, deliverable_qa_out_path)

    sig_valid = verify_receipt_signature(qa_receipt)
    errors = list(qa_receipt.errors)
    if not sig_valid:
        errors.append("DELIVERABLE_QA_SIGNATURE_INVALID")

    stage_ok = bool(qa_receipt.ok and sig_valid and not errors)
    stage_receipt = StageReceipt(
        stage="deliverable_qa_gate",
        ok=stage_ok,
        provenance=qa_receipt.grounding_provenance,
        errors=list(dict.fromkeys(errors)),
        details={
            "qa_receipt_sha256": qa_receipt.receipt_sha256,
            "qa_signature_valid": sig_valid,
            "content_path": qa_receipt.content_path,
            "content_sha256": qa_receipt.content_sha256,
            "checks": qa_receipt.checks,
        },
        elapsed_ms=int((time.monotonic() - t0) * 1000),
    )
    return stage_receipt, qa_receipt


def run_truth_check_gauntlet(
    *,
    repo_root: str | Path,
    artifact_path: str | Path,
    kind: str = "external_oss_bounty_pr",
    spec: Mapping[str, Any] | str | None = None,
    evidence: Mapping[str, Any] | None = None,
    strict_isolation: bool = False,
    blind_witness_judge: JudgeFn | None = None,
    smoke_command: Sequence[str] | str | None = None,
    smoke_timeout_s: float = DEFAULT_SMOKE_TIMEOUT_S,
    cul_receipt_path: str | Path | None = None,
    cul_receipt: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    source_path: str | Path | None = None,
    source_text: str | None = None,
    readback_attestation: Mapping[str, Any] | None = None,
    readback_attestation_path: str | Path | None = None,
    attested_sha256: str | None = None,
    reviewer: str | None = None,
    author: str | None = None,
    audio_path: str | Path | None = None,
    synth_manifest_path: str | Path | None = None,
    deterministic_only: bool = False,
    jev_evaluator: Callable[[Mapping[str, Any], Sequence[Mapping[str, Any]]], Any] | None = None,
    deliverable_qa_out_path: str | Path | None = None,
    head_sha: str | None = None,
    require_head_sha: bool = True,
) -> TruthCheckReceiptV1:
    """Execute the 3-stage fail-closed Truth-Check gauntlet and return a signed receipt."""
    resolved_repo = Path(repo_root).resolve()
    resolved_artifact = Path(artifact_path)
    if not resolved_artifact.is_absolute():
        resolved_artifact = (resolved_repo / resolved_artifact).resolve()
    else:
        resolved_artifact = resolved_artifact.resolve()

    resolved_head = (head_sha or "").strip() or _resolve_git_head_sha(resolved_repo)
    artifact_sha256 = _compute_artifact_sha256(resolved_artifact)

    top_errors: list[str] = []
    if require_head_sha and not resolved_head:
        top_errors.append("MISSING_HEAD_SHA")

    # Stage 1: Blind-Witness Spec-vs-Evidence Audit (hiding builder prose)
    stage_1 = _run_stage_1_blind_witness(
        spec=spec,
        evidence=evidence,
        strict_isolation=strict_isolation,
        blind_witness_judge=blind_witness_judge,
    )

    # Stage 2: Real Execution Smoke / Ghost Hands Verification
    stage_2 = _run_stage_2_real_execution(
        kind=kind,
        repo_root=resolved_repo,
        smoke_command=smoke_command,
        smoke_timeout_s=smoke_timeout_s,
        cul_receipt_path=cul_receipt_path,
        cul_receipt=cul_receipt,
    )

    # Stage 3: DeliverableQAGate Full-Content Grounding
    stage_3, _qa_receipt = _run_stage_3_deliverable_qa(
        kind=kind,
        artifact_path=resolved_artifact,
        source_path=source_path,
        source_text=source_text,
        cul_receipt_path=cul_receipt_path,
        cul_receipt=cul_receipt,
        readback_attestation=readback_attestation,
        readback_attestation_path=readback_attestation_path,
        attested_sha256=attested_sha256,
        reviewer=reviewer,
        author=author,
        audio_path=audio_path,
        synth_manifest_path=synth_manifest_path,
        deterministic_only=deterministic_only,
        jev_evaluator=jev_evaluator,
        deliverable_qa_out_path=deliverable_qa_out_path,
    )

    stage_objects = (stage_1, stage_2, stage_3)
    stages_map = {st.stage: st.to_dict() for st in stage_objects}
    digests_map = {st.stage: st.receipt_sha256 for st in stage_objects}

    for st in stage_objects:
        top_errors.extend(st.errors)

    all_errors = list(dict.fromkeys(top_errors))
    all_stages_ok = all(st.ok for st in stage_objects)
    ok = bool(all_stages_ok and not all_errors)

    receipt = TruthCheckReceiptV1(
        ok=ok,
        repo_root=str(resolved_repo),
        head_sha=resolved_head,
        artifact_path=str(resolved_artifact),
        artifact_sha256=artifact_sha256,
        kind=str(kind),
        stages=stages_map,
        stage_receipt_digests=digests_map,
        errors=all_errors,
    )
    _emit_ledger_best_effort(ok, all_errors, resolved_head)
    return receipt


def verify_truth_check_receipt(
    receipt: Mapping[str, Any] | TruthCheckReceiptV1,
) -> tuple[bool, list[str]]:
    """Verify outer SHA-256 signature, stage signatures, digests, and fail-closed status."""
    errors: list[str] = []
    data = receipt.to_dict() if isinstance(receipt, TruthCheckReceiptV1) else dict(receipt)

    if data.get("schema_version") != "TruthCheckReceiptV1":
        errors.append("INVALID_SCHEMA_VERSION")

    if not verify_receipt_signature(data):
        errors.append("OUTER_SIGNATURE_INVALID")

    stages = data.get("stages")
    digests = data.get("stage_receipt_digests")
    if not isinstance(stages, Mapping):
        errors.append("MISSING_STAGES_MAP")
        return False, errors
    if not isinstance(digests, Mapping):
        errors.append("MISSING_STAGE_DIGESTS_MAP")
        return False, errors

    for stage_name in REQUIRED_STAGES:
        st_obj = stages.get(stage_name)
        if not isinstance(st_obj, Mapping):
            errors.append(f"MISSING_STAGE:{stage_name}")
            continue
        if not verify_receipt_signature(st_obj):
            errors.append(f"STAGE_SIGNATURE_INVALID:{stage_name}")
        expected_digest = str(digests.get(stage_name) or "").strip().lower()
        actual_digest = str(st_obj.get("receipt_sha256") or "").strip().lower()
        if not expected_digest or expected_digest != actual_digest:
            errors.append(f"STAGE_DIGEST_MISMATCH:{stage_name}")
        if data.get("ok") is True and st_obj.get("ok") is not True:
            errors.append(f"INCONSISTENT_OK_STAGE_FAILED:{stage_name}")

    if data.get("ok") is True and data.get("errors"):
        errors.append("INCONSISTENT_OK_WITH_ERRORS")

    return len(errors) == 0, list(dict.fromkeys(errors))


def write_truth_check_receipt(
    receipt: TruthCheckReceiptV1,
    out_path: str | Path,
) -> Path:
    """Persist a signed ``TruthCheckReceiptV1`` JSON file to disk."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(receipt.to_json(indent=2) + "\n", encoding="utf-8")
    return target


__all__ = [
    "DEFAULT_SMOKE_TIMEOUT_S",
    "REQUIRED_STAGES",
    "StageReceipt",
    "TruthCheckReceiptV1",
    "run_truth_check_gauntlet",
    "verify_truth_check_receipt",
    "write_truth_check_receipt",
]
