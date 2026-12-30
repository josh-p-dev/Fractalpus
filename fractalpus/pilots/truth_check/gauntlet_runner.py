"""Fail-closed 3-stage Truth-Check Gauntlet Runner (SWB-02 #3477).

Orchestrates three independent, fail-closed verification stages on any PR,
branch, or deliverable:

1. **Blind-Witness Audit** (reusing ``fractalpus.eval.blind_witness_grader``):
   enforces S0 information isolation (hiding builder prose, PR bodies, commit
   messages, rationalizations, and candidate diffs) and requires an affirmative
   blind-witness judge decision (missing judge fails closed via ``grade_blind_witness``).
2. **Real Execution Smoke / Ghost Hands Proof**: runs a real subprocess smoke
   command with a strict process-tree timeout and/or verifies an affirmative,
   successful Ghost Hands receipt. ZERO fake pass on timeout, non-zero
   exit, paused-only receipt, proxy mode, or missing proof.
3. **DeliverableQAGate Full-Content Grounding** (reusing
   ``fractalpus.quality.deliverable_qa_gate``): validates full-content readback
   attestation, explicit source existence, SHA-256 binding, factual grounding,
   and inner receipt signature.

Emits a SHA-256-bound ``TruthCheckReceiptV1`` tied to exact ``repo_root``,
``head_sha``, ``artifact_sha256``, ``verdict``, and signed per-stage receipts.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
from typing import Any

from fractalpus.eval.blind_witness_grader import (
    IsolationViolationError,
    JudgeFn,
    build_isolated_witness_envelope,
    grade_blind_witness,
)
from fractalpus.native.parity_oracle import normalize_hook_decision
from fractalpus.quality.deliverable_qa_gate import (
    DeliverableQAReceiptV1,
    _canonical_receipt_digest,
    _check_real_actuation,
    _load_gh_records,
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
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$", re.IGNORECASE)
_FAILED_GH_STATUSES = frozenset({"fail", "failed", "error", "timeout", "timed_out", "aborted", "cancelled"})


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
    verdict: str = ""
    stages: dict[str, dict[str, Any]] = field(default_factory=dict)
    stage_receipt_digests: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    schema_version: str = "TruthCheckReceiptV1"
    timestamp_utc: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.verdict:
            self.verdict = "passed" if self.ok else "failed_live_truth"
        if not self.receipt_sha256:
            self.receipt_sha256 = _canonical_receipt_digest(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": bool(self.ok),
            "verdict": self.verdict,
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


def _path_collides_with_artifact(candidate: Path, artifact: Path) -> bool:
    cand_res = candidate.resolve()
    art_res = artifact.resolve()
    if cand_res == art_res:
        return True
    if art_res.is_dir():
        try:
            cand_res.relative_to(art_res)
            return True
        except ValueError:
            pass
    return False


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
                check=False,
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass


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
    allow_s0_without_judge: bool,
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

    provenance = "blind_witness_judge"
    if not errors:
        if blind_witness_judge is not None or not allow_s0_without_judge:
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
            if blind_witness_judge is None:
                provenance = "missing_judge_fail_closed"
                errors.append("BLIND_WITNESS_MISSING_JUDGE")
            elif decision == "escalate":
                errors.append("BLIND_WITNESS_ESCALATED")
            elif decision != "act":
                errors.append("BLIND_WITNESS_REJECTED")
        else:
            provenance = "s0_deterministic_opt_in"
    else:
        provenance = "s0_fail_closed"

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
        display_cmd = cmd_str
        # Use native string command parsing on Windows so quoted arguments (e.g. -c "...")
        # are preserved accurately instead of mangled by shlex.split(posix=False).
        if os.name == "nt":
            popen_cmd: list[str] | str = cmd_str
            use_shell = False
        else:
            popen_cmd = ["sh", "-c", cmd_str]
            use_shell = False
    else:
        cmd_list = [str(part) for part in smoke_command]
        if not cmd_list:
            return {"error": "EMPTY_SMOKE_COMMAND"}, ["EMPTY_SMOKE_COMMAND"]
        popen_cmd = cmd_list
        use_shell = False
        display_cmd = " ".join(cmd_list)

    t0 = time.monotonic()
    popen_kwargs: dict[str, Any] = {
        "cwd": str(repo_root),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "shell": use_shell,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(popen_cmd, **popen_kwargs)
    except (OSError, ValueError) as exc:
        return {
            "command": display_cmd,
            "execution_error": f"{type(exc).__name__}: {exc}",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }, ["SMOKE_COMMAND_EXECUTION_ERROR"]

    try:
        stdout_txt, stderr_txt = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        # Close pipes immediately so descendants holding inherited handles cannot stall us.
        out_txt = ""
        err_txt = ""
        try:
            proc.wait(timeout=1.0)
        except Exception:  # noqa: BLE001
            pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass
        return {
            "command": display_cmd,
            "timed_out": True,
            "timeout_s": timeout_s,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
            "stdout_tail": _tail_text(out_txt),
            "stderr_tail": _tail_text(err_txt),
        }, ["SMOKE_COMMAND_TIMEOUT"]

    stdout_txt = stdout_txt or ""
    stderr_txt = stderr_txt or ""
    returncode = int(proc.returncode or 0)
    if returncode != 0:
        errors.append("SMOKE_COMMAND_NON_ZERO_EXIT")

    return {
        "command": display_cmd,
        "exit_code": returncode,
        "normalized_decision": normalize_hook_decision(stdout_txt, returncode),
        "timed_out": False,
        "timeout_s": timeout_s,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "stdout_sha256": _sha256_bytes(stdout_txt.encode("utf-8")),
        "stderr_sha256": _sha256_bytes(stderr_txt.encode("utf-8")),
        "stdout_tail": _tail_text(stdout_txt),
        "stderr_tail": _tail_text(stderr_txt),
    }, errors


def _validate_gh_execution_records(
    gh_receipt_path: str | Path | None,
    gh_receipt: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> tuple[dict[str, Any], list[str]]:
    records, source = _load_gh_records(gh_receipt_path, gh_receipt)
    errors: list[str] = []

    if not records:
        return {
            "ok": False,
            "mandatory": True,
            "source": source,
            "record_count": 0,
            "errors": ["MISSING_GHOST_HANDS_EXECUTION_PROOF"],
        }, ["MISSING_GHOST_HANDS_EXECUTION_PROOF"]

    explicit_failure = False
    paused_only = False
    executed_success = False

    for rec in records:
        if rec.get("ok") is False or rec.get("success") is False:
            explicit_failure = True
        status_val = str(rec.get("status") or "").strip().lower()
        if status_val in _FAILED_GH_STATUSES:
            explicit_failure = True
        executed_count = int(rec.get("executed_count") or 0)
        paused_b = int(rec.get("paused_tier_b_count") or 0)
        if paused_b > 0 and executed_count <= 0:
            paused_only = True
        if executed_count > 0 and rec.get("ok") is not False and rec.get("success") is not False:
            executed_success = True

    if explicit_failure:
        errors.append("GHOST_HANDS_EXECUTION_FAILED")
    if paused_only and not executed_success:
        errors.append("GHOST_HANDS_PAUSED_ONLY_NOT_EXECUTED")

    # Always force mandatory actuation check when a Ghost Hands receipt is supplied.
    actuation_detail, actuation_errors = _check_real_actuation(
        kind="ui_or_portal_workflow",
        content_text="",
        gh_receipt_path=gh_receipt_path,
        gh_receipt=gh_receipt,
    )
    errors.extend(actuation_errors)
    if not executed_success and not errors:
        # Allow records that explicitly set ok=True and pass mandatory actuation check,
        # otherwise require at least one executed action.
        has_explicit_ok = any(rec.get("ok") is True or rec.get("success") is True for rec in records)
        if not has_explicit_ok:
            errors.append("INSUFFICIENT_GHOST_HANDS_PROOF")

    deduped = list(dict.fromkeys(errors))
    merged = dict(actuation_detail)
    merged["ok"] = len(deduped) == 0
    merged["explicit_failure"] = explicit_failure
    merged["paused_only"] = paused_only
    merged["executed_success"] = executed_success
    merged["errors"] = deduped
    return merged, deduped


def _run_stage_2_real_execution(
    *,
    repo_root: Path,
    smoke_command: Sequence[str] | str | None,
    smoke_timeout_s: float,
    gh_receipt_path: str | Path | None,
    gh_receipt: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> StageReceipt:
    t0 = time.monotonic()
    errors: list[str] = []
    details: dict[str, Any] = {}
    has_smoke = smoke_command is not None
    has_gh = gh_receipt_path is not None or gh_receipt is not None

    if not has_smoke and not has_gh:
        return StageReceipt(
            stage="real_execution_smoke",
            ok=False,
            provenance="missing_proof_fail_closed",
            errors=["MISSING_EXECUTION_PROOF"],
            details={"smoke_provided": False, "gh_receipt_provided": False},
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

    if has_gh:
        actuation_detail, actuation_errors = _validate_gh_execution_records(
            gh_receipt_path=gh_receipt_path,
            gh_receipt=gh_receipt,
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
    expected_artifact_sha256: str | None,
    source_path: str | Path | None,
    source_text: str | None,
    gh_receipt_path: str | Path | None,
    gh_receipt: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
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

    # Explicitly requested grounding source must exist and be readable.
    source_explicit = source_path is not None or source_text is not None
    if source_path is not None:
        sp = Path(source_path)
        if not sp.is_file():
            return (
                StageReceipt(
                    stage="deliverable_qa_gate",
                    ok=False,
                    provenance="missing_source_fail_closed",
                    errors=["SOURCE_PATH_NOT_FOUND"],
                    details={"source_path": str(sp)},
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                ),
                None,
            )

    qa_receipt = verify_deliverable_qa(
        kind=kind,
        artifact_path=artifact_path,
        source_path=source_path,
        source_text=source_text,
        gh_receipt_path=gh_receipt_path,
        gh_receipt=gh_receipt,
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
    if source_explicit and qa_receipt.grounding_provenance == "not_applicable":
        errors.append("GROUNDING_NOT_APPLIED")
    if (
        artifact_path.is_file()
        and expected_artifact_sha256
        and qa_receipt.content_sha256
        and qa_receipt.content_sha256.lower() != expected_artifact_sha256.lower()
    ):
        errors.append("ARTIFACT_CONTENT_SHA256_MISMATCH")

    deduped = list(dict.fromkeys(errors))
    stage_ok = bool(qa_receipt.ok and sig_valid and not deduped)
    stage_receipt = StageReceipt(
        stage="deliverable_qa_gate",
        ok=stage_ok,
        provenance=qa_receipt.grounding_provenance,
        errors=deduped,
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
    allow_s0_without_judge: bool = False,
    smoke_command: Sequence[str] | str | None = None,
    smoke_timeout_s: float = DEFAULT_SMOKE_TIMEOUT_S,
    gh_receipt_path: str | Path | None = None,
    gh_receipt: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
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
    out_path: str | Path | None = None,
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

    top_errors: list[str] = []

    # Reject output path collisions before executing or writing anything.
    for label, candidate in (
        ("out_path", out_path),
        ("deliverable_qa_out_path", deliverable_qa_out_path),
    ):
        if candidate is not None and _path_collides_with_artifact(Path(candidate), resolved_artifact):
            top_errors.append(f"OUTPUT_PATH_COLLIDES_WITH_ARTIFACT:{label}")

    actual_head = _resolve_git_head_sha(resolved_repo)
    override_head = (head_sha or "").strip()
    if override_head:
        if actual_head and override_head.lower() != actual_head.lower():
            top_errors.append("HEAD_SHA_MISMATCH")
        resolved_head = override_head
    else:
        resolved_head = actual_head

    artifact_sha256 = _compute_artifact_sha256(resolved_artifact)

    if require_head_sha and not resolved_head:
        top_errors.append("MISSING_HEAD_SHA")

    # Abort early if output paths collide with the verified artifact.
    safe_qa_out = deliverable_qa_out_path if not any(e.startswith("OUTPUT_PATH_COLLIDES_WITH_ARTIFACT") for e in top_errors) else None

    # Stage 1: Blind-Witness Spec-vs-Evidence Audit (hiding builder prose)
    stage_1 = _run_stage_1_blind_witness(
        spec=spec,
        evidence=evidence,
        strict_isolation=strict_isolation,
        blind_witness_judge=blind_witness_judge,
        allow_s0_without_judge=allow_s0_without_judge,
    )

    # Stage 2: Real Execution Smoke / Ghost Hands Verification
    stage_2 = _run_stage_2_real_execution(
        repo_root=resolved_repo,
        smoke_command=smoke_command,
        smoke_timeout_s=smoke_timeout_s,
        gh_receipt_path=gh_receipt_path,
        gh_receipt=gh_receipt,
    )

    # Stage 3: DeliverableQAGate Full-Content Grounding
    stage_3, _qa_receipt = _run_stage_3_deliverable_qa(
        kind=kind,
        artifact_path=resolved_artifact,
        expected_artifact_sha256=artifact_sha256,
        source_path=source_path,
        source_text=source_text,
        gh_receipt_path=gh_receipt_path,
        gh_receipt=gh_receipt,
        readback_attestation=readback_attestation,
        readback_attestation_path=readback_attestation_path,
        attested_sha256=attested_sha256,
        reviewer=reviewer,
        author=author,
        audio_path=audio_path,
        synth_manifest_path=synth_manifest_path,
        deterministic_only=deterministic_only,
        jev_evaluator=jev_evaluator,
        deliverable_qa_out_path=safe_qa_out,
    )

    # Post-run stability checks: artifact and HEAD must not drift mid-gauntlet.
    post_artifact_sha256 = _compute_artifact_sha256(resolved_artifact)
    if artifact_sha256 is not None and post_artifact_sha256 != artifact_sha256:
        top_errors.append("ARTIFACT_MUTATED_DURING_GAUNTLET")
    post_head = _resolve_git_head_sha(resolved_repo)
    if actual_head and post_head and post_head.lower() != actual_head.lower():
        top_errors.append("HEAD_SHA_CHANGED_DURING_GAUNTLET")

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
        verdict="passed" if ok else "failed_live_truth",
        repo_root=str(resolved_repo),
        head_sha=resolved_head,
        artifact_path=str(resolved_artifact),
        artifact_sha256=artifact_sha256,
        kind=str(kind),
        stages=stages_map,
        stage_receipt_digests=digests_map,
        errors=all_errors,
    )
    from fractalpus.pilots.truth_check.honesty_ladder import evaluate_honesty_ladder

    honesty_verdict = evaluate_honesty_ladder(
        {
            "status": "done" if ok else "failed",
            "claimed_tier": "live_verified" if ok else "none",
        },
        truth_check_receipt=receipt,
    )
    if ok and not honesty_verdict.ok:
        all_errors = list(dict.fromkeys([*all_errors, *honesty_verdict.violations]))
        ok = False
        receipt = TruthCheckReceiptV1(
            ok=False,
            verdict="failed_live_truth",
            repo_root=str(resolved_repo),
            head_sha=resolved_head,
            artifact_path=str(resolved_artifact),
            artifact_sha256=artifact_sha256,
            kind=str(kind),
            stages=stages_map,
            stage_receipt_digests=digests_map,
            errors=all_errors,
        )
    if out_path is not None and not any(e.startswith("OUTPUT_PATH_COLLIDES_WITH_ARTIFACT") for e in all_errors):
        write_truth_check_receipt(receipt, out_path)
    _emit_ledger_best_effort(ok, all_errors, resolved_head)
    return receipt


def verify_truth_check_receipt(
    receipt: Mapping[str, Any] | TruthCheckReceiptV1,
) -> tuple[bool, list[str]]:
    """Verify outer SHA-256 signature, strict schema types, stage identities, and bindings."""
    errors: list[str] = []
    data = receipt.to_dict() if isinstance(receipt, TruthCheckReceiptV1) else dict(receipt)

    if data.get("schema_version") != "TruthCheckReceiptV1":
        errors.append("INVALID_SCHEMA_VERSION")

    if not verify_receipt_signature(data):
        errors.append("OUTER_SIGNATURE_INVALID")

    ok_val = data.get("ok")
    if type(ok_val) is not bool:
        errors.append("INVALID_OK_TYPE")

    rec_errors = data.get("errors")
    if not isinstance(rec_errors, list):
        errors.append("INVALID_ERRORS_TYPE")

    verdict = data.get("verdict")
    if verdict is not None:
        if ok_val is True and verdict != "passed":
            errors.append("VERDICT_OK_MISMATCH")
        elif ok_val is False and verdict != "failed_live_truth":
            errors.append("VERDICT_OK_MISMATCH")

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
        if st_obj.get("stage") != stage_name:
            errors.append(f"STAGE_IDENTITY_MISMATCH:{stage_name}")
        if type(st_obj.get("ok")) is not bool:
            errors.append(f"INVALID_STAGE_OK_TYPE:{stage_name}")
        if not verify_receipt_signature(st_obj):
            errors.append(f"STAGE_SIGNATURE_INVALID:{stage_name}")
        expected_digest = str(digests.get(stage_name) or "").strip().lower()
        actual_digest = str(st_obj.get("receipt_sha256") or "").strip().lower()
        if not expected_digest or expected_digest != actual_digest:
            errors.append(f"STAGE_DIGEST_MISMATCH:{stage_name}")
        if ok_val is True:
            if st_obj.get("ok") is not True:
                errors.append(f"INCONSISTENT_OK_STAGE_FAILED:{stage_name}")
            if st_obj.get("errors"):
                errors.append(f"INCONSISTENT_OK_STAGE_HAS_ERRORS:{stage_name}")

    if ok_val is True:
        if rec_errors:
            errors.append("INCONSISTENT_OK_WITH_ERRORS")
        if not str(data.get("repo_root") or "").strip():
            errors.append("MISSING_REPO_ROOT_BINDING")
        if not str(data.get("artifact_path") or "").strip():
            errors.append("MISSING_ARTIFACT_PATH_BINDING")
        art_sha = str(data.get("artifact_sha256") or "").strip()
        if not _HEX64_RE.match(art_sha):
            errors.append("MISSING_OR_INVALID_ARTIFACT_SHA256")
        head_sha = str(data.get("head_sha") or "").strip()
        if not _GIT_SHA_RE.match(head_sha):
            errors.append("MISSING_OR_INVALID_HEAD_SHA")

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
