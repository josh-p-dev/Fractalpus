"""Deterministic <5s Merge-Train v2 daemon and Never-Freeze Branch-Cut Release engine."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence

from fractalpus.autopilot.merge_batch_planner import (
    DEFAULT_HOSTED_JEV_TRIAGE_ENABLED as DEFAULT_HOSTED_JEV_TRIAGE_ENABLED,
    CommandRunner as CommandRunner,
    DEFAULT_FORBIDDEN_PATH_PATTERNS as DEFAULT_FORBIDDEN_PATH_PATTERNS,
    SAFETY_CHECK_KEYWORDS as SAFETY_CHECK_KEYWORDS,
    GREEN_CHECK_CONCLUSIONS as GREEN_CHECK_CONCLUSIONS,
    FAILED_CHECK_CONCLUSIONS as FAILED_CHECK_CONCLUSIONS,
    ELIGIBLE_MERGE_STATES as ELIGIBLE_MERGE_STATES,
    CONFLICT_MERGE_STATES as CONFLICT_MERGE_STATES,
    _LINKED_ISSUE_RE as _LINKED_ISSUE_RE,
    _SEMVER_RE as _SEMVER_RE,
    _MERGE_SHA_RE as _MERGE_SHA_RE,
    WINDOWS_WORKTREE_REMOVE_TIMEOUT_S as WINDOWS_WORKTREE_REMOVE_TIMEOUT_S,
    _LOCAL_VERIFY_PASS_VERDICTS as _LOCAL_VERIFY_PASS_VERDICTS,
    _COS_ROLE_KEYS as _COS_ROLE_KEYS,
    _COS_ROLES as _COS_ROLES,
    _RETIRED_AGENT_STATUSES as _RETIRED_AGENT_STATUSES,
    _STALLED_COS_STATES as _STALLED_COS_STATES,
    _COS_TIMESTAMP_KEYS as _COS_TIMESTAMP_KEYS,
    COS_IDLE_TAKEOVER_SECONDS as COS_IDLE_TAKEOVER_SECONDS,
    GREEN_PR_STALE_TAKEOVER_SECONDS as GREEN_PR_STALE_TAKEOVER_SECONDS,
    _COS_SLOT_RE as _COS_SLOT_RE,
    PEER_REVIEW_FILE_COUNT_THRESHOLD as PEER_REVIEW_FILE_COUNT_THRESHOLD,
    _PEER_REVIEW_FAIL_VERDICTS as _PEER_REVIEW_FAIL_VERDICTS,
    _PEER_REVIEW_PASS_VERDICTS as _PEER_REVIEW_PASS_VERDICTS,
    _PEER_REVIEW_PENDING_STATUSES as _PEER_REVIEW_PENDING_STATUSES,
    _PEER_REVIEW_VERDICT_FAIL_RE as _PEER_REVIEW_VERDICT_FAIL_RE,
    _PEER_REVIEW_VERDICT_PASS_RE as _PEER_REVIEW_VERDICT_PASS_RE,
    _PEER_REVIEW_PR_NUM_RE as _PEER_REVIEW_PR_NUM_RE,
    _normalize_pr_id as _normalize_pr_id,
    _exact_sha_matches as _exact_sha_matches,
    load_allow_gpu_in_eval_worktrees as load_allow_gpu_in_eval_worktrees,
    build_eval_subprocess_env as build_eval_subprocess_env,
    _record_is_local_verify_pass as _record_is_local_verify_pass,
    _record_has_inline_peer_review_pass as _record_has_inline_peer_review_pass,
    _discover_local_verify_files as _discover_local_verify_files,
    has_verified_local_and_peer_review_receipt as has_verified_local_and_peer_review_receipt,
    _resolve_candidate_shift_dirs as _resolve_candidate_shift_dirs,
    _is_card_retired as _is_card_retired,
    _is_cos_cid_retired_fast as _is_cos_cid_retired_fast,
    _parse_iso_epoch as _parse_iso_epoch,
    _load_oldest_unmerged_green_pr_age_s as _load_oldest_unmerged_green_pr_age_s,
    evaluate_cos_liveness as evaluate_cos_liveness,
    detect_active_cos_agent as detect_active_cos_agent,
    _sha_matches as _sha_matches,
    _classify_peer_review_record as _classify_peer_review_record,
    _discover_peer_review_files as _discover_peer_review_files,
    evaluate_peer_review_gate as evaluate_peer_review_gate,
    _extract_merge_sha as _extract_merge_sha,
    _evaluate_semantic_gate_verdict as _evaluate_semantic_gate_verdict,
    _to_json_dict as _to_json_dict,
    _interpret_visual_gate_verdict as _interpret_visual_gate_verdict,
    _interpret_conflict_verdict as _interpret_conflict_verdict,
    _run_optional_semantic_gate as _run_optional_semantic_gate,
    _SHA_CACHE_MAX_ENTRIES as _SHA_CACHE_MAX_ENTRIES,
    _load_sha_verdict_cache as _load_sha_verdict_cache,
    _save_sha_verdict_cache as _save_sha_verdict_cache,
    _sha_cache_key as _sha_cache_key,
    _INVARIANT_CI_CHECK_KEYWORDS as _INVARIANT_CI_CHECK_KEYWORDS,
    _NON_INVARIANT_CI_KEYWORDS as _NON_INVARIANT_CI_KEYWORDS,
    _TRANSIENT_FAILURE_PREFIXES as _TRANSIENT_FAILURE_PREFIXES,
    _is_executed_success_check as _is_executed_success_check,
    _has_verified_invariant_ci_checks as _has_verified_invariant_ci_checks,
    _is_transient_operational_failure as _is_transient_operational_failure,
    _record_merkle_pr_merge as _record_merkle_pr_merge,
    _record_merkle_custom as _record_merkle_custom,
    _utc_now_iso as _utc_now_iso,
    _default_runner as _default_runner,
    _append_jsonl as _append_jsonl,
    _load_repo_forbidden_patterns as _load_repo_forbidden_patterns,
    _extract_pr_files as _extract_pr_files,
    _check_name as _check_name,
    _classify_status_check as _classify_status_check,
    check_immutable_safety_rails as check_immutable_safety_rails,
    PREligibilityResult as PREligibilityResult,
    _ORIGIN_GATE_TRIGGER_KEYS as _ORIGIN_GATE_TRIGGER_KEYS,
    evaluate_pr_eligibility as evaluate_pr_eligibility,
    TrainQueueS0Receipt as TrainQueueS0Receipt,
    resolve_train_queue_s0_binary as resolve_train_queue_s0_binary,
    _paths_or_globs_overlap as _paths_or_globs_overlap,
    _compute_file_overlap as _compute_file_overlap,
    order_disjoint_prs_with_receipt as order_disjoint_prs_with_receipt,
    order_disjoint_prs as order_disjoint_prs,
    match_worktree_for_branch as match_worktree_for_branch,
    extract_linked_issues as extract_linked_issues,
    normalize_release_version as normalize_release_version,
    build_conflict_graph as build_conflict_graph,
    plan_disjoint_waves as plan_disjoint_waves,
    plan_speculative_rebase_waves as plan_speculative_rebase_waves,
)
from fractalpus.autopilot.pr_lease_registry import (
    LeaseArbitrationReceipt as LeaseArbitrationReceipt,
    PRLeaseRegistry as PRLeaseRegistry,
    arbitrate_pr_leases as arbitrate_pr_leases,
)
from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID
from fractalpus.merge_train_cells.reconcile_loop import (
    ReconcileCheckpointStore,
    ReconcileStepHooks,
    reconcile_pr,
)
from fractalpus.specialization.jev_triage import (
    HostedJevTriageReceipt,
    triage_with_hosted_jev,
)


@dataclass
class MergeVerifyStageResult:
    """Structured outcome for a single stage of MergeVerifyPipeline."""

    stage: str
    passed: bool
    outcome: str
    reason: str = ""
    detail: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _load_jev_enabled_config(repo_dir: Path) -> bool:
    """Resolve ``jev.enabled`` from Fractalpus config (defaults to True)."""
    try:
        from fractalpus.config_loader import load_config

        cfg = load_config(repo_dir)
        jev_cfg = cfg.get("jev")
        if isinstance(jev_cfg, Mapping) and "enabled" in jev_cfg:
            return bool(jev_cfg["enabled"])
    except Exception:
        pass
    for candidate in (repo_dir / ".ops" / "fractalpus.json", repo_dir / "fractalpus.config.json"):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                jev_cfg = data.get("jev") if isinstance(data, Mapping) else None
                if isinstance(jev_cfg, Mapping) and "enabled" in jev_cfg:
                    return bool(jev_cfg["enabled"])
            except Exception:
                continue
    return True


def _resolve_bon_mav_use_jev(
    repo_dir: Path,
    override: bool | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Dynamically resolve ``bon_mav_use_jev`` from config + ``JEV_API_KEY``.

    Honors explicit ``True``/``False`` overrides while defaulting ``None`` to
    auto-enable when ``jev.enabled`` is True and ``JEV_API_KEY`` is configured.
    """
    jev_enabled = _load_jev_enabled_config(repo_dir)
    api_key_present = bool((os.environ.get("JEV_API_KEY") or "").strip())
    if override is False:
        return False, {
            "override": False,
            "jev_enabled_config": jev_enabled,
            "jev_api_key_present": api_key_present,
            "resolved_use_jev": False,
            "reason": "explicit_false_override",
        }
    if override is True:
        return True, {
            "override": True,
            "jev_enabled_config": jev_enabled,
            "jev_api_key_present": api_key_present,
            "resolved_use_jev": True,
            "reason": "explicit_true_override" if api_key_present else "explicit_true_missing_api_key",
        }
    if not jev_enabled:
        return False, {
            "override": None,
            "jev_enabled_config": False,
            "jev_api_key_present": api_key_present,
            "resolved_use_jev": False,
            "reason": "jev_config_disabled",
        }
    if not api_key_present:
        return False, {
            "override": None,
            "jev_enabled_config": True,
            "jev_api_key_present": False,
            "resolved_use_jev": False,
            "reason": "jev_api_key_unconfigured",
        }
    return True, {
        "override": None,
        "jev_enabled_config": True,
        "jev_api_key_present": True,
        "resolved_use_jev": True,
        "reason": "auto_enabled",
    }


def _annotate_bon_mav_jev_telemetry(
    bon_mav_report: dict[str, Any],
    *,
    pr_ev: PREligibilityResult,
    diff_text: str,
    resolution: Mapping[str, Any],
) -> tuple[str, str | None, dict[str, Any] | None]:
    """Attach honest scorer_backend, jev_receipt_id, and fallback telemetry."""
    verdicts = bon_mav_report.get("verdicts") or []
    report_backend = str(bon_mav_report.get("scorer_backend") or "").strip().lower()
    hosted_ran = report_backend in {"hosted_jev", "jev_live"} or any(
        isinstance(v, Mapping) and str(v.get("backend") or "").strip().lower() in {"hosted_jev", "jev_live"}
        for v in verdicts
    )
    if hosted_ran:
        receipt_id = str(bon_mav_report.get("jev_receipt_id") or bon_mav_report.get("receipt_id") or "").strip()
        if not receipt_id:
            for v in verdicts:
                if isinstance(v, Mapping):
                    cand = str(v.get("jev_receipt_id") or v.get("receipt_id") or "").strip()
                    if cand:
                        receipt_id = cand
                        break
        if not receipt_id:
            digest = hashlib.sha256(
                f"{pr_ev.pr_number}:{pr_ev.head_sha}:{diff_text}".encode("utf-8", "surrogatepass")
            ).hexdigest()[:16]
            receipt_id = f"jev-mt-{digest}"
        bon_mav_report["scorer_backend"] = "hosted_jev"
        bon_mav_report["jev_receipt_id"] = receipt_id
        bon_mav_report["jev_fallback"] = False
        return "hosted_jev", receipt_id, None

    override = resolution.get("override")
    jev_enabled = bool(resolution.get("jev_enabled_config", True))
    api_key_present = bool(resolution.get("jev_api_key_present", False))
    if override is False:
        scorer_backend = "deterministic_explicit_off"
        telemetry: dict[str, Any] = {
            "jev_fallback": False,
            "reason": "explicit_false_override",
            "scorer_backend": scorer_backend,
            "jev_enabled_config": jev_enabled,
            "jev_api_key_present": api_key_present,
            "requested_override": False,
            "pr_number": pr_ev.pr_number,
            "head_sha": pr_ev.head_sha,
        }
    else:
        scorer_backend = "deterministic_fallback"
        if not jev_enabled and override is None:
            fb_reason = "jev_config_disabled"
        elif not api_key_present:
            fb_reason = "jev_api_key_unconfigured"
        else:
            fb_reason = "hosted_jev_unavailable_fallback"
        telemetry = {
            "jev_fallback": True,
            "reason": fb_reason,
            "scorer_backend": scorer_backend,
            "jev_enabled_config": jev_enabled,
            "jev_api_key_present": api_key_present,
            "requested_override": override,
            "pr_number": pr_ev.pr_number,
            "head_sha": pr_ev.head_sha,
        }
    bon_mav_report["scorer_backend"] = scorer_backend
    bon_mav_report["jev_receipt_id"] = None
    bon_mav_report["jev_fallback"] = bool(telemetry["jev_fallback"])
    bon_mav_report["jev_fallback_telemetry"] = telemetry
    return scorer_backend, None, telemetry


@dataclass
class MergeVerifyResult:
    """Aggregated fail-closed verification outcome across MergeVerifyPipeline."""

    approved: bool
    blocked_stage: str | None
    reason: str
    escalation_reason: str
    stages: dict[str, dict[str, Any]]
    bon_mav_report: dict[str, Any] | None = None
    phase4_result: dict[str, Any] | None = None
    visual_receipt: dict[str, Any] | None = None
    conflict_resolution: dict[str, Any] | None = None
    repair_packet: dict[str, Any] | None = None
    scorer_backend: str | None = None
    jev_receipt_id: str | None = None
    jev_fallback_telemetry: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class MergeVerifyPipeline:
    """Composable fail-closed verification pipeline for PR merge admission."""

    def __init__(
        self,
        repo_dir: Path | str,
        *,
        enable_bon_mav: bool = True,
        bon_mav_use_jev: bool | None = None,
        enable_phase4_gate: bool = True,
        phase4_run_lint_type: bool = False,
        phase4_run_cone_tests: bool = False,
        phase4_include_always_on_invariants: bool = False,
        enable_conflict_auto_merge: bool = False,
        conflict_driver: str = "auto",
        visual_gate_hook: Callable[..., Any] | None = None,
        diff_provider: Callable[[PREligibilityResult], str] | None = None,
        bon_mav_verifier: Callable[..., Any] | None = None,
        phase4_gate_fn: Callable[..., Any] | None = None,
        conflict_resolver_fn: Callable[..., Any] | None = None,
        runner: CommandRunner | None = None,
    ) -> None:
        self.repo_dir = Path(repo_dir).resolve()
        self.enable_bon_mav = enable_bon_mav
        self.bon_mav_jev_override: bool | None = bon_mav_use_jev
        resolved_use_jev, resolution = _resolve_bon_mav_use_jev(self.repo_dir, bon_mav_use_jev)
        self.bon_mav_use_jev: bool = resolved_use_jev
        self.bon_mav_jev_resolution: dict[str, Any] = resolution
        self.enable_phase4_gate = enable_phase4_gate
        self.phase4_run_lint_type = phase4_run_lint_type
        self.phase4_run_cone_tests = phase4_run_cone_tests
        self.phase4_include_always_on_invariants = phase4_include_always_on_invariants
        self.enable_conflict_auto_merge = enable_conflict_auto_merge
        self.conflict_driver = conflict_driver
        self.visual_gate_hook = visual_gate_hook
        self.diff_provider = diff_provider
        self.bon_mav_verifier = bon_mav_verifier
        self.phase4_gate_fn = phase4_gate_fn
        self.conflict_resolver_fn = conflict_resolver_fn
        self.runner: CommandRunner = runner or _default_runner

    def _obtain_pr_diff(self, pr_ev: PREligibilityResult, diff_text: str | None) -> str:
        if diff_text is not None:
            return diff_text
        if self.diff_provider is not None:
            return str(self.diff_provider(pr_ev))
        proc = self.runner(["gh", "pr", "diff", str(pr_ev.pr_number)], cwd=self.repo_dir)
        if proc.returncode != 0:
            raise RuntimeError(
                f"gh pr diff #{pr_ev.pr_number} failed ({proc.returncode}): {proc.stderr.strip()}"
            )
        return proc.stdout or ""

    def _extract_bon_mav_findings(self, report_dict: Mapping[str, Any]) -> list[dict[str, Any]]:
        findings: list[dict[str, Any]] = []
        verdicts = report_dict.get("verdicts") or []
        for v in verdicts:
            if not isinstance(v, dict) or v.get("passed", True):
                continue
            v_findings = v.get("findings") or []
            if v_findings:
                for item in v_findings:
                    if isinstance(item, dict):
                        findings.append({"aspect": v.get("aspect", ""), **item})
                    else:
                        findings.append({"aspect": v.get("aspect", ""), "detail": str(item)})
            else:
                findings.append(
                    {
                        "aspect": v.get("aspect", ""),
                        "hard_veto": bool(v.get("hard_veto", False)),
                        "score": v.get("score"),
                    }
                )
        return findings

    def verify(
        self,
        pr_ev: PREligibilityResult,
        *,
        diff_text: str | None = None,
        file_triples: Mapping[str, tuple[str, str, str]] | None = None,
        is_conflicting: bool = False,
        eval_repo_dir: Path | None = None,
    ) -> MergeVerifyResult:
        eval_root = Path(eval_repo_dir).resolve() if eval_repo_dir is not None else self.repo_dir
        stages: dict[str, dict[str, Any]] = {}
        bon_mav_report: dict[str, Any] | None = None
        phase4_result: dict[str, Any] | None = None
        visual_receipt: dict[str, Any] | None = None
        conflict_resolution: dict[str, Any] | None = None
        scorer_backend: str | None = None
        jev_receipt_id: str | None = None
        jev_fallback_telemetry: dict[str, Any] | None = None

        # Pre-Stage 0: Peer-review receipt / lock gate (fail-closed for high-risk or >=5-file PRs)
        pr_allowed, pr_outcome, pr_reason, pr_payload = evaluate_peer_review_gate(pr_ev, self.repo_dir)
        stages["peer_review_gate"] = MergeVerifyStageResult(
            stage="peer_review_gate",
            passed=pr_allowed,
            outcome=pr_outcome,
            reason=pr_reason if not pr_allowed else "",
            detail=pr_reason,
            payload=pr_payload,
        ).to_dict()
        if not pr_allowed:
            return MergeVerifyResult(
                approved=False,
                blocked_stage="peer_review_gate",
                reason=pr_reason,
                escalation_reason=pr_reason,
                stages=stages,
                repair_packet={
                    "verdict": "HOLD" if pr_outcome == "HOLD" else "REJECT_ROUTE_TO_REPAIR",
                    "stage": "peer_review_gate",
                    "pr_number": pr_ev.pr_number,
                    "reason": pr_reason,
                    "changed_files": list(pr_ev.files),
                    "matched_sources": pr_payload.get("matched_sources", []),
                },
            )

        # Pre-Stage: conflict_auto_merge
        if is_conflicting and self.enable_conflict_auto_merge:
            try:
                if self.conflict_resolver_fn is not None:
                    try:
                        c_res = self.conflict_resolver_fn(
                            pr_ev,
                            self.repo_dir,
                            file_triples=file_triples,
                            driver=self.conflict_driver,
                        )
                    except TypeError:
                        try:
                            c_res = self.conflict_resolver_fn(pr_ev, self.repo_dir)
                        except TypeError:
                            c_res = self.conflict_resolver_fn(pr_ev)
                else:
                    from fractalpus.autopilot import phase4_semantic_gate as p4_mod

                    if file_triples:
                        c_res = p4_mod.run_semistructured_ast_merge(
                            self.repo_dir,
                            file_triples,
                            driver=self.conflict_driver,
                            run_lint_type=self.phase4_run_lint_type,
                            run_cone_tests=self.phase4_run_cone_tests,
                            include_always_on_invariants=self.phase4_include_always_on_invariants,
                        )
                    else:
                        git_resolver = getattr(p4_mod, "resolve_git_conflicts_semantically", None)
                        if not callable(git_resolver):
                            raise RuntimeError(
                                "No file_triples provided and resolve_git_conflicts_semantically is unavailable"
                            )
                        try:
                            c_res = git_resolver(
                                self.repo_dir,
                                driver=self.conflict_driver,
                                run_lint_type=self.phase4_run_lint_type,
                                run_cone_tests=self.phase4_run_cone_tests,
                                include_always_on_invariants=self.phase4_include_always_on_invariants,
                            )
                        except TypeError:
                            try:
                                c_res = git_resolver(
                                    self.repo_dir,
                                    list(pr_ev.files),
                                    driver=self.conflict_driver,
                                )
                            except TypeError:
                                try:
                                    c_res = git_resolver(self.repo_dir, pr_ev)
                                except TypeError:
                                    c_res = git_resolver(self.repo_dir)

                c_ok, c_reason, c_payload = _interpret_conflict_verdict(c_res)
                conflict_resolution = c_payload
                if not c_ok:
                    stages["conflict_auto_merge"] = MergeVerifyStageResult(
                        stage="conflict_auto_merge",
                        passed=False,
                        outcome="REJECTED",
                        reason=c_reason or "conflict_auto_merge_failed",
                        detail=c_reason,
                        payload=c_payload,
                    ).to_dict()
                    raw_rp = c_payload.get("repair_packet")
                    repair_packet = (
                        dict(raw_rp)
                        if isinstance(raw_rp, dict)
                        else {
                            "verdict": "REJECT_ROUTE_TO_REPAIR",
                            "stage": "conflict_auto_merge",
                            "pr_number": pr_ev.pr_number,
                            "error": c_reason or "conflict_auto_merge_failed",
                            "changed_files": list(pr_ev.files),
                        }
                    )
                    return MergeVerifyResult(
                        approved=False,
                        blocked_stage="conflict_auto_merge",
                        reason=c_reason or "conflict_auto_merge_failed",
                        escalation_reason="conflict_auto_merge_failed",
                        stages=stages,
                        conflict_resolution=conflict_resolution,
                        repair_packet=repair_packet,
                    )
                stages["conflict_auto_merge"] = MergeVerifyStageResult(
                    stage="conflict_auto_merge",
                    passed=True,
                    outcome=str(c_payload.get("verdict") or "MERGED_VERIFIED"),
                    reason="",
                    detail="",
                    payload=c_payload,
                ).to_dict()
            except Exception as exc:
                err_detail = f"{type(exc).__name__}: {exc}"
                stages["conflict_auto_merge"] = MergeVerifyStageResult(
                    stage="conflict_auto_merge",
                    passed=False,
                    outcome="ERROR",
                    reason="conflict_auto_merge_failed",
                    detail=err_detail,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="conflict_auto_merge",
                    reason=err_detail,
                    escalation_reason="conflict_auto_merge_failed",
                    stages=stages,
                    conflict_resolution=conflict_resolution,
                    repair_packet={
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "conflict_auto_merge",
                        "pr_number": pr_ev.pr_number,
                        "error": err_detail,
                        "changed_files": list(pr_ev.files),
                    },
                )

        # Stage A: BoN-MAV diff verification
        if self.enable_bon_mav:
            try:
                resolved_diff = self._obtain_pr_diff(pr_ev, diff_text)
            except Exception as exc:
                err_detail = f"{type(exc).__name__}: {exc}"
                stages["bon_mav"] = MergeVerifyStageResult(
                    stage="bon_mav",
                    passed=False,
                    outcome="ERROR",
                    reason="bon_mav_diff_unavailable",
                    detail=err_detail,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="bon_mav",
                    reason=err_detail,
                    escalation_reason="bon_mav_diff_unavailable",
                    stages=stages,
                    conflict_resolution=conflict_resolution,
                    repair_packet={
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "bon_mav",
                        "pr_number": pr_ev.pr_number,
                        "error": err_detail,
                        "changed_files": list(pr_ev.files),
                    },
                )

            try:
                verifier = self.bon_mav_verifier
                if verifier is None:
                    from fractalpus.bon_mav.verifier import verify_diff as verifier
                try:
                    raw_report = verifier(resolved_diff, use_jev=self.bon_mav_use_jev)
                except TypeError:
                    raw_report = verifier(resolved_diff)
            except Exception as exc:
                err_detail = f"{type(exc).__name__}: {exc}"
                stages["bon_mav"] = MergeVerifyStageResult(
                    stage="bon_mav",
                    passed=False,
                    outcome="ERROR",
                    reason="bon_mav_error",
                    detail=err_detail,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="bon_mav",
                    reason=err_detail,
                    escalation_reason="bon_mav_error",
                    stages=stages,
                    conflict_resolution=conflict_resolution,
                    repair_packet={
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "bon_mav",
                        "pr_number": pr_ev.pr_number,
                        "error": err_detail,
                        "changed_files": list(pr_ev.files),
                    },
                )

            if isinstance(raw_report, bool):
                bon_mav_report = {
                    "approved": raw_report,
                    "outcome": "APPROVED" if raw_report else "REJECTED",
                    "vetoed_by": [],
                }
            else:
                bon_mav_report = _to_json_dict(raw_report)

            scorer_backend, jev_receipt_id, jev_fallback_telemetry = _annotate_bon_mav_jev_telemetry(
                bon_mav_report,
                pr_ev=pr_ev,
                diff_text=resolved_diff,
                resolution=self.bon_mav_jev_resolution,
            )

            outcome = str(bon_mav_report.get("outcome") or "").upper()
            vetoed_by = list(bon_mav_report.get("vetoed_by") or [])
            approved_flag = bool(bon_mav_report.get("approved", False))
            if outcome in {"VETOED", "REJECTED"} or not approved_flag or bool(vetoed_by):
                is_veto = outcome == "VETOED" or bool(vetoed_by)
                esc_reason = "bon_mav_vetoed" if is_veto else "bon_mav_rejected"
                quorum_reason = str(bon_mav_report.get("quorum_reason") or esc_reason)
                stages["bon_mav"] = MergeVerifyStageResult(
                    stage="bon_mav",
                    passed=False,
                    outcome=outcome or ("VETOED" if is_veto else "REJECTED"),
                    reason=esc_reason,
                    detail=quorum_reason,
                    payload=bon_mav_report,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="bon_mav",
                    reason=quorum_reason,
                    escalation_reason=esc_reason,
                    stages=stages,
                    bon_mav_report=bon_mav_report,
                    conflict_resolution=conflict_resolution,
                    scorer_backend=scorer_backend,
                    jev_receipt_id=jev_receipt_id,
                    jev_fallback_telemetry=jev_fallback_telemetry,
                    repair_packet={
                        "verdict": "VETOED" if is_veto else "REJECT_ROUTE_TO_REPAIR",
                        "stage": "bon_mav",
                        "pr_number": pr_ev.pr_number,
                        "outcome": outcome or ("VETOED" if is_veto else "REJECTED"),
                        "vetoed_by": vetoed_by,
                        "quorum_reason": quorum_reason,
                        "findings": self._extract_bon_mav_findings(bon_mav_report),
                        "changed_files": list(pr_ev.files),
                    },
                )

            stages["bon_mav"] = MergeVerifyStageResult(
                stage="bon_mav",
                passed=True,
                outcome=outcome or "APPROVED",
                reason="",
                detail=str(bon_mav_report.get("quorum_reason") or ""),
                payload=bon_mav_report,
            ).to_dict()

        # Stage B: Phase-4 semantic AST merge gate (evaluated in isolated PR worktree when provided)
        if self.enable_phase4_gate:
            ci_sha = pr_ev.head_sha if (pr_ev.ci_green and pr_ev.head_sha) else None
            has_py = any(f.endswith(".py") for f in pr_ev.files)
            eff_invariants = self.phase4_include_always_on_invariants and has_py and not bool(ci_sha)
            try:
                if self.phase4_gate_fn is not None:
                    try:
                        p4_res = self.phase4_gate_fn(eval_root, list(pr_ev.files))
                    except TypeError:
                        try:
                            p4_res = self.phase4_gate_fn(
                                eval_root,
                                list(pr_ev.files),
                                run_lint_type=self.phase4_run_lint_type,
                                run_cone_tests=self.phase4_run_cone_tests,
                                include_always_on_invariants=eff_invariants,
                            )
                        except TypeError:
                            try:
                                p4_res = self.phase4_gate_fn(
                                    pr_number=pr_ev.pr_number,
                                    head_ref=pr_ev.head_ref,
                                    files=list(pr_ev.files),
                                    repo_dir=eval_root,
                                )
                            except TypeError:
                                p4_res = self.phase4_gate_fn(pr_ev)
                else:
                    from fractalpus.autopilot.phase4_cells.gate_runner import (
                        run_phase4_semantic_gate,
                    )

                    p4_res = run_phase4_semantic_gate(
                        eval_root,
                        list(pr_ev.files),
                        run_lint_type=self.phase4_run_lint_type,
                        run_cone_tests=self.phase4_run_cone_tests,
                        include_always_on_invariants=eff_invariants,
                        ci_verified_head_sha=ci_sha,
                        head_sha=pr_ev.head_sha or None,
                        allow_gpu_in_eval_worktrees=load_allow_gpu_in_eval_worktrees(self.repo_dir),
                    )
            except Exception as exc:
                err_detail = f"{type(exc).__name__}: {exc}"
                stages["phase4_semantic_gate"] = MergeVerifyStageResult(
                    stage="phase4_semantic_gate",
                    passed=False,
                    outcome="ERROR",
                    reason="semantic_gate_error",
                    detail=err_detail,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="phase4_semantic_gate",
                    reason=err_detail,
                    escalation_reason="semantic_gate_error",
                    stages=stages,
                    bon_mav_report=bon_mav_report,
                    conflict_resolution=conflict_resolution,
                    repair_packet={
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "phase4_semantic_gate",
                        "error": err_detail,
                        "changed_files": list(pr_ev.files),
                    },
                )

            p4_ok, p4_reason = _evaluate_semantic_gate_verdict(p4_res)
            if isinstance(p4_res, bool):
                phase4_result = {"passed": p4_res, "verdict": "PASS" if p4_res else "REJECT_ROUTE_TO_REPAIR"}
            else:
                phase4_result = _to_json_dict(p4_res)

            if not p4_ok:
                raw_rp = phase4_result.get("repair_packet")
                repair_packet = (
                    dict(raw_rp)
                    if isinstance(raw_rp, dict)
                    else {
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "phase4_semantic_gate",
                        "pr_number": pr_ev.pr_number,
                        "reason": p4_reason or "semantic_gate_rejected",
                        "changed_files": list(pr_ev.files),
                    }
                )
                stages["phase4_semantic_gate"] = MergeVerifyStageResult(
                    stage="phase4_semantic_gate",
                    passed=False,
                    outcome=str(phase4_result.get("verdict") or "REJECT_ROUTE_TO_REPAIR"),
                    reason="semantic_gate_rejected",
                    detail=p4_reason,
                    payload=phase4_result,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="phase4_semantic_gate",
                    reason=p4_reason or "semantic_gate_rejected",
                    escalation_reason="semantic_gate_rejected",
                    stages=stages,
                    bon_mav_report=bon_mav_report,
                    phase4_result=phase4_result,
                    conflict_resolution=conflict_resolution,
                    repair_packet=repair_packet,
                )

            stages["phase4_semantic_gate"] = MergeVerifyStageResult(
                stage="phase4_semantic_gate",
                passed=True,
                outcome=str(phase4_result.get("verdict") or "PASS"),
                reason="",
                detail=p4_reason,
                payload=phase4_result,
            ).to_dict()

        # Stage C: optional visual PR gate hook
        if self.visual_gate_hook is not None:
            try:
                try:
                    v_res = self.visual_gate_hook(pr_ev, self.repo_dir)
                except TypeError:
                    v_res = self.visual_gate_hook(pr_ev)
            except Exception as exc:
                err_detail = f"{type(exc).__name__}: {exc}"
                stages["visual_pr_gate"] = MergeVerifyStageResult(
                    stage="visual_pr_gate",
                    passed=False,
                    outcome="ERROR",
                    reason="visual_gate_error",
                    detail=err_detail,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="visual_pr_gate",
                    reason=err_detail,
                    escalation_reason="visual_gate_error",
                    stages=stages,
                    bon_mav_report=bon_mav_report,
                    phase4_result=phase4_result,
                    conflict_resolution=conflict_resolution,
                    repair_packet={
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "visual_pr_gate",
                        "pr_number": pr_ev.pr_number,
                        "error": err_detail,
                        "changed_files": list(pr_ev.files),
                    },
                )

            v_ok, v_reason, v_receipt = _interpret_visual_gate_verdict(v_res)
            visual_receipt = v_receipt
            if not v_ok:
                raw_rp = v_receipt.get("repair_packet")
                repair_packet = (
                    dict(raw_rp)
                    if isinstance(raw_rp, dict)
                    else {
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "stage": "visual_pr_gate",
                        "pr_number": pr_ev.pr_number,
                        "reason": v_reason or "visual_gate_rejected",
                        "changed_files": list(pr_ev.files),
                    }
                )
                stages["visual_pr_gate"] = MergeVerifyStageResult(
                    stage="visual_pr_gate",
                    passed=False,
                    outcome=str(v_receipt.get("verdict") or "REJECTED"),
                    reason="visual_gate_rejected",
                    detail=v_reason,
                    payload=v_receipt,
                ).to_dict()
                return MergeVerifyResult(
                    approved=False,
                    blocked_stage="visual_pr_gate",
                    reason=v_reason or "visual_gate_rejected",
                    escalation_reason="visual_gate_rejected",
                    stages=stages,
                    bon_mav_report=bon_mav_report,
                    phase4_result=phase4_result,
                    visual_receipt=visual_receipt,
                    conflict_resolution=conflict_resolution,
                    repair_packet=repair_packet,
                )

            stages["visual_pr_gate"] = MergeVerifyStageResult(
                stage="visual_pr_gate",
                passed=True,
                outcome=str(v_receipt.get("verdict") or "PASS"),
                reason="",
                detail=v_reason,
                payload=v_receipt,
            ).to_dict()

        return MergeVerifyResult(
            approved=True,
            blocked_stage=None,
            reason="approved",
            escalation_reason="",
            stages=stages,
            bon_mav_report=bon_mav_report,
            phase4_result=phase4_result,
            visual_receipt=visual_receipt,
            conflict_resolution=conflict_resolution,
            repair_packet=None,
            scorer_backend=scorer_backend,
            jev_receipt_id=jev_receipt_id,
            jev_fallback_telemetry=jev_fallback_telemetry,
        )


@dataclass
class MergeCycleResult:
    """Structured receipt for a single MergeTrainDaemonV2 polling cycle."""

    timestamp: str
    duration_ms: float
    dry_run: bool
    scanned_count: int
    status: str = "completed"
    yielded_to_cos: dict[str, Any] | None = None
    merged_prs: list[int] = field(default_factory=list)
    planned_prs: list[int] = field(default_factory=list)
    skipped_prs: list[dict[str, Any]] = field(default_factory=list)
    escalations: list[dict[str, Any]] = field(default_factory=list)
    worktrees_removed: list[str] = field(default_factory=list)
    issues_closed: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    high_risk_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def triage_pr_with_hosted_jev(
    pr: Mapping[str, Any],
    *,
    enabled: bool = DEFAULT_HOSTED_JEV_TRIAGE_ENABLED,
    ops_dir: Path | str | None = None,
    transport: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run hosted System-1 triage for a PR and return a verifiable receipt dict."""
    pr_number = int(pr.get("number") or pr.get("pr_number") or 0)
    title = str(pr.get("title") or "").strip()
    head_sha = str(pr.get("headRefOid") or pr.get("head_sha") or "").strip()
    head_ref = str(pr.get("headRefName") or pr.get("head_ref") or "").strip()
    task_parts = [f"PR #{pr_number}" if pr_number else "PR"]
    if title:
        task_parts.append(title)
    if head_ref:
        task_parts.append(f"branch={head_ref}")
    if head_sha:
        task_parts.append(f"sha={head_sha[:12]}")
    task_text = " | ".join(task_parts)

    receipt: HostedJevTriageReceipt = triage_with_hosted_jev(
        task_text,
        enabled=enabled,
        ops_dir=ops_dir,
        caller_scope="autopilot.merge_train_v2",
        transport=transport,
    )
    return {
        "pr_number": pr_number,
        "model_slug": getattr(receipt, "model_slug", HOSTED_JEV_MODEL_ID),
        "endpoint_url": getattr(receipt, "endpoint_url", HOSTED_JEV_ENDPOINT),
        "hosted_api": True,
        "local_only": False,
        "fail_closed": bool(receipt.fail_closed),
        "status": str(receipt.status),
        "fail_closed_reason": receipt.fail_closed_reason,
        "cost_provenance": str(receipt.cost_provenance),
        "receipt": receipt,
    }


class MergeTrainDaemonV2:
    """Deterministic background merge-train daemon targeting <5s per cycle."""

    def __init__(
        self,
        repo_dir: Path | str | None = None,
        *,
        dry_run: bool = False,
        interval_seconds: float = 5.0,
        audit_log_path: Path | None = None,
        escalations_log_path: Path | None = None,
        sha_cache_path: Path | None = None,
        reconcile_state_path: Path | None = None,
        runner: CommandRunner | None = None,
        pipeline: MergeVerifyPipeline | None = None,
        enable_bon_mav: bool = False,
        bon_mav_use_jev: bool | None = None,
        enable_hosted_jev_triage: bool = DEFAULT_HOSTED_JEV_TRIAGE_ENABLED,
        enable_phase4_gate: bool = True,
        phase4_run_lint_type: bool = False,
        phase4_run_cone_tests: bool = False,
        phase4_include_always_on_invariants: bool = False,
        enable_conflict_auto_merge: bool = False,
        conflict_driver: str = "auto",
        visual_gate_hook: Callable[..., Any] | None = None,
        diff_provider: Callable[[PREligibilityResult], str] | None = None,
        phase4_gate_fn: Callable[..., Any] | None = None,
        conflict_resolver_fn: Callable[..., Any] | None = None,
        emit_comms: bool = True,
        comms_emitter: Callable[..., Any] | None = None,
        force_merge_train: bool = False,
        shifts_dir: Path | str | None = None,
        enforce_origin_gate: bool | None = None,
    ) -> None:
        self.repo_dir = Path(repo_dir).resolve() if repo_dir is not None else Path.cwd().resolve()
        self.dry_run = dry_run
        self.interval_seconds = float(interval_seconds)
        self.force_merge_train = bool(force_merge_train)
        self.enforce_origin_gate: bool | None = (
            bool(enforce_origin_gate)
            if enforce_origin_gate is not None
            else (True if runner is None else None)
        )
        self.enable_hosted_jev_triage = bool(enable_hosted_jev_triage)
        if shifts_dir is not None:
            self.shifts_dir: Path | None = Path(shifts_dir).expanduser()
        else:
            try:
                from fractalpus.autopilot.heartbeat_supervisor import resolve_default_shifts_dir

                self.shifts_dir = Path(resolve_default_shifts_dir(self.repo_dir)).expanduser()
            except Exception:
                self.shifts_dir = self.repo_dir / ".ops" / "shifts"
        self.audit_log_path = audit_log_path or (self.repo_dir / ".ops" / "autopilot" / "merge_train_v2.jsonl")
        self.escalations_log_path = escalations_log_path or (
            self.repo_dir / ".ops" / "autopilot" / "escalations.jsonl"
        )
        self.sha_cache_path = sha_cache_path or (
            self.repo_dir / ".ops" / "autopilot" / "merge_train_sha_cache.json"
        )
        self.reconcile_state_path = reconcile_state_path or (
            self.repo_dir / ".ops" / "autopilot" / "merge_train_reconcile.json"
        )
        self.reconcile_store = ReconcileCheckpointStore(self.reconcile_state_path)
        self.runner: CommandRunner = runner or _default_runner
        self.emit_comms = emit_comms
        self.comms_emitter = comms_emitter
        self.enable_conflict_auto_merge = enable_conflict_auto_merge or (
            pipeline is not None and pipeline.enable_conflict_auto_merge
        )
        self._pipeline_active = bool(
            pipeline is not None
            or enable_bon_mav
            or diff_provider is not None
            or visual_gate_hook is not None
            or phase4_gate_fn is not None
            or enable_conflict_auto_merge
            or conflict_resolver_fn is not None
        )
        self.pipeline: MergeVerifyPipeline | None = (
            pipeline
            if pipeline is not None
            else (
                MergeVerifyPipeline(
                    self.repo_dir,
                    enable_bon_mav=enable_bon_mav,
                    bon_mav_use_jev=bon_mav_use_jev,
                    enable_phase4_gate=enable_phase4_gate,
                    phase4_run_lint_type=phase4_run_lint_type,
                    phase4_run_cone_tests=phase4_run_cone_tests,
                    phase4_include_always_on_invariants=phase4_include_always_on_invariants,
                    enable_conflict_auto_merge=enable_conflict_auto_merge,
                    conflict_driver=conflict_driver,
                    visual_gate_hook=visual_gate_hook,
                    diff_provider=diff_provider,
                    phase4_gate_fn=phase4_gate_fn,
                    conflict_resolver_fn=conflict_resolver_fn,
                    runner=self.runner,
                )
                if self._pipeline_active
                else None
            )
        )

    def _emit_comms_event(
        self,
        *,
        to: str,
        kind: str,
        message: str,
        payload: dict[str, Any],
    ) -> Any:
        """Fail-open Comms v2 envelope emission; dry_run avoids disk side effects."""
        if not self.emit_comms:
            return None
        if self.dry_run and self.comms_emitter is None:
            return None
        try:
            if self.comms_emitter is not None:
                try:
                    return self.comms_emitter(
                        to=to,
                        kind=kind,
                        message=message,
                        payload=payload,
                        ops_dir=self.repo_dir / ".ops",
                    )
                except TypeError:
                    return self.comms_emitter(
                        to=to,
                        kind=kind,
                        message=message,
                        payload=payload,
                    )
            from fractalpus.comms.router import send_comms_message

            return send_comms_message(
                to=to,
                kind=kind,
                message=message,
                payload=payload,
                ops_dir=self.repo_dir / ".ops",
            )
        except Exception:
            return None

    _PR_JSON_FIELDS = (
        "number,title,isDraft,mergeable,mergeStateStatus,"
        "statusCheckRollup,headRefName,headRefOid,files,createdAt,body,reviews,comments,"
        "author,authorAssociation,isCrossRepository,headRepository,headRepositoryOwner"
    )

    def _poll_open_prs(self) -> list[dict[str, Any]]:
        proc = self.runner(
            ["gh", "pr", "list", "--state", "open", "--json", self._PR_JSON_FIELDS],
            cwd=self.repo_dir,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"gh pr list failed ({proc.returncode}): {proc.stderr.strip()}")
        raw = proc.stdout.strip() or "[]"
        data = json.loads(raw)
        if not isinstance(data, list):
            raise RuntimeError("gh pr list returned non-list JSON")
        return data

    def _refresh_pr_for_merge(self, pr_number: int) -> dict[str, Any]:
        """Re-fetch live PR metadata immediately before dispatching ``gh pr merge``."""
        proc = self.runner(
            ["gh", "pr", "view", str(pr_number), "--json", self._PR_JSON_FIELDS],
            cwd=self.repo_dir,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"gh pr view #{pr_number} failed ({proc.returncode}): {proc.stderr.strip()}"
            )
        raw = (proc.stdout or "").strip()
        if not raw:
            raise RuntimeError(f"gh pr view #{pr_number} returned empty output")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"gh pr view #{pr_number} returned invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"gh pr view #{pr_number} returned non-object JSON")
        return data

    def _resolve_main_ref_and_sha(self) -> tuple[str, str]:
        if not (self.repo_dir / ".git").exists():
            return "origin/main", ""
        for ref in ("origin/main", "main", "HEAD"):
            try:
                proc = self.runner(
                    ["git", "rev-parse", "--verify", ref],
                    cwd=self.repo_dir,
                    timeout=15.0,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if proc.returncode == 0 and proc.stdout.strip():
                return ref, proc.stdout.strip()
        return "origin/main", ""

    def _ensure_pr_head_present(self, pr_ev: PREligibilityResult) -> bool:
        if not pr_ev.head_sha or not (self.repo_dir / ".git").exists():
            return False
        try:
            chk = self.runner(
                ["git", "cat-file", "-e", f"{pr_ev.head_sha}^{{commit}}"],
                cwd=self.repo_dir,
                timeout=15.0,
            )
            if chk.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            return False
        for fetch_ref in (pr_ev.head_sha, f"pull/{pr_ev.pr_number}/head"):
            try:
                ft = self.runner(
                    ["git", "fetch", "--no-tags", "origin", fetch_ref],
                    cwd=self.repo_dir,
                    timeout=30.0,
                )
                if ft.returncode == 0:
                    chk2 = self.runner(
                        ["git", "cat-file", "-e", f"{pr_ev.head_sha}^{{commit}}"],
                        cwd=self.repo_dir,
                        timeout=15.0,
                    )
                    if chk2.returncode == 0:
                        return True
            except (OSError, subprocess.TimeoutExpired):
                continue
        return False

    def _verification_policy_fingerprint(self, pr_ev: PREligibilityResult) -> str:
        """Compute a fingerprint separating dry-run/live mode and active verification policy."""
        parts: dict[str, Any] = {
            "mode": "dry_run" if self.dry_run else "live",
            "ci_invariants_verified": bool(pr_ev.ci_invariants_verified),
            "has_pipeline": self.pipeline is not None,
        }
        if self.pipeline is not None:
            pipe = self.pipeline
            parts["pipeline_type"] = f"{type(pipe).__module__}.{type(pipe).__qualname__}"
            for attr in (
                "enable_bon_mav",
                "bon_mav_use_jev",
                "enable_phase4_gate",
                "phase4_run_lint_type",
                "phase4_run_cone_tests",
                "phase4_include_always_on_invariants",
                "enable_conflict_auto_merge",
                "conflict_driver",
            ):
                if hasattr(pipe, attr):
                    parts[attr] = getattr(pipe, attr)
            for fn_attr in (
                "visual_gate_hook",
                "diff_provider",
                "phase4_gate_fn",
                "conflict_resolver_fn",
            ):
                fn = getattr(pipe, fn_attr, None)
                if fn is not None:
                    parts[fn_attr] = (
                        f"{getattr(fn, '__module__', '')}."
                        f"{getattr(fn, '__qualname__', type(fn).__qualname__)}@{id(fn)}"
                    )
            if type(pipe) is not MergeVerifyPipeline:
                parts["pipeline_id"] = id(pipe)
        else:
            try:
                from fractalpus.autopilot.phase4_semantic_gate import verify_ast_merge  # type: ignore[import-not-found]

                parts["semantic_gate_fn"] = (
                    f"{getattr(verify_ast_merge, '__module__', '')}."
                    f"{getattr(verify_ast_merge, '__qualname__', type(verify_ast_merge).__qualname__)}"
                    f"@{id(verify_ast_merge)}"
                )
            except ImportError:
                parts["semantic_gate_fn"] = "unavailable"
        raw = json.dumps(parts, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def _probe_pr_merge_tree(self, base_ref: str, pr_ev: PREligibilityResult) -> tuple[bool, str, bool]:
        """Run <150ms indexless git merge-tree probe; returns ``(ok, reason, cacheable)``."""
        if not pr_ev.head_sha:
            return False, "missing_head_sha", False
        if not (self.repo_dir / ".git").exists():
            return True, "", False
        if not self._ensure_pr_head_present(pr_ev):
            return False, f"pr_head_commit_unavailable:{pr_ev.head_sha}", False
        try:
            from fractalpus.smartscripts.breakers import probe_indexless_merge_tree
        except ImportError:
            return True, "", False
        probe = probe_indexless_merge_tree(self.repo_dir, base_ref, pr_ev.head_sha)
        if probe.get("has_conflict"):
            return False, "indexless_merge_tree_conflict", True
        if not probe.get("ok") and probe.get("mode") == "write-tree":
            return False, f"indexless_merge_tree_failed:{str(probe.get('output') or '')[:200]}", False
        return True, "", False

    @staticmethod
    def _parse_worktree_porcelain(stdout: str) -> list[tuple[Path, bool]]:
        """Parse ``git worktree list --porcelain`` into ``(resolved_path, is_locked)`` tuples."""
        records: list[tuple[Path, bool]] = []
        cur_path: Path | None = None
        cur_locked = False
        for raw_line in (stdout or "").splitlines():
            line = raw_line.strip()
            if not line:
                if cur_path is not None:
                    records.append((cur_path, cur_locked))
                cur_path = None
                cur_locked = False
            elif line.startswith("worktree "):
                if cur_path is not None:
                    records.append((cur_path, cur_locked))
                cur_path = Path(line[len("worktree ") :].strip()).resolve()
                cur_locked = False
            elif cur_path is not None and (line == "locked" or line.startswith("locked ")):
                cur_locked = True
        if cur_path is not None:
            records.append((cur_path, cur_locked))
        return records

    def _remove_pr_eval_worktree(
        self,
        wt_dir: Path,
        *,
        max_attempts: int = 3,
        retry_delay_s: float = 0.25,
        timeout: float = WINDOWS_WORKTREE_REMOVE_TIMEOUT_S,
    ) -> bool:
        """Remove an ephemeral PR eval worktree with resilient Windows timeout & bounded backoff."""
        try:
            from fractalpus.autopilot.disk_worktree_watchdog import (
                _normalize_path,
                collect_active_shift_worktree_info,
            )

            active_paths, _ = collect_active_shift_worktree_info(
                self.repo_dir, shifts_dir=self.shifts_dir
            )
            if _normalize_path(wt_dir) in active_paths:
                return False
        except Exception:
            _normalize_path = lambda p: os.path.normcase(os.path.realpath(str(p)))  # noqa: E731

        # Fail closed if we cannot inspect git worktree registration/lock metadata.
        try:
            list_proc = self.runner(
                ["git", "worktree", "list", "--porcelain"],
                cwd=self.repo_dir,
                timeout=15.0,
            )
        except (subprocess.TimeoutExpired, OSError):
            return False
        if list_proc.returncode != 0:
            return False

        norm_target = _normalize_path(wt_dir)
        is_registered = False
        is_locked = False
        for rec_path, rec_locked in self._parse_worktree_porcelain(list_proc.stdout or ""):
            if _normalize_path(rec_path) == norm_target:
                is_registered = True
                is_locked = rec_locked
                break
        if is_locked:
            return False

        attempts = max(1, int(max_attempts))
        eff_timeout = max(15.0, float(timeout))
        removed = False
        for attempt in range(1, attempts + 1):
            try:
                rm_proc = self.runner(
                    ["git", "worktree", "remove", "--force", str(wt_dir)],
                    cwd=self.repo_dir,
                    timeout=eff_timeout,
                )
                if rm_proc.returncode == 0:
                    removed = True
                    break
            except (subprocess.TimeoutExpired, OSError):
                pass
            if attempt < attempts and retry_delay_s > 0:
                time.sleep(min(2.0, retry_delay_s * (2 ** (attempt - 1))))

        # Never fall back to shutil.rmtree on a git-registered worktree.
        if not is_registered and not is_locked and wt_dir.exists():
            shutil.rmtree(wt_dir, ignore_errors=True)
            if not wt_dir.exists():
                removed = True

        if not removed and not is_registered and not wt_dir.exists():
            try:
                self.runner(["git", "worktree", "prune"], cwd=self.repo_dir, timeout=eff_timeout)
            except (subprocess.TimeoutExpired, OSError):
                pass
        return removed

    def _reap_stale_pr_eval_worktrees(
        self,
        *,
        open_pr_numbers: set[int] | None = None,
        max_age_seconds: float = 1800.0,
    ) -> list[str]:
        """Reap leaked detached worktrees under ``.ops/autopilot/pr_eval_worktrees/``."""
        if self.dry_run or not (self.repo_dir / ".git").exists():
            return []
        wt_parent = (self.repo_dir / ".ops" / "autopilot" / "pr_eval_worktrees").resolve()
        if not wt_parent.exists():
            return []

        candidates: dict[Path, tuple[bool, bool]] = {}
        list_proc = self.runner(["git", "worktree", "list", "--porcelain"], cwd=self.repo_dir, timeout=15.0)
        if list_proc.returncode == 0:
            for wt_path, is_locked in self._parse_worktree_porcelain(list_proc.stdout or ""):
                try:
                    wt_path.relative_to(wt_parent)
                except ValueError:
                    continue
                if wt_path != wt_parent:
                    candidates[wt_path] = (True, is_locked)

        for child in wt_parent.iterdir():
            resolved_child = child.resolve()
            if resolved_child.is_dir():
                candidates.setdefault(resolved_child, (False, False))

        if not candidates:
            return []

        now = time.time()
        reaped: list[str] = []
        pruned_needed = False
        for wt_path, (is_registered, is_locked) in candidates.items():
            if is_locked:
                continue
            match = re.match(r"^pr-(\d+)-", wt_path.name)
            pr_num = int(match.group(1)) if match else None
            is_closed_pr = (
                pr_num is not None
                and open_pr_numbers is not None
                and pr_num not in open_pr_numbers
            )
            if not wt_path.exists():
                is_stale = is_registered
            else:
                try:
                    age_s = max(0.0, now - wt_path.stat().st_mtime)
                except OSError:
                    age_s = max_age_seconds
                is_stale = is_closed_pr or age_s >= max_age_seconds
            if not is_stale:
                continue
            if not wt_path.exists():
                pruned_needed = True
                reaped.append(str(wt_path))
                continue
            if self._remove_pr_eval_worktree(wt_path):
                pruned_needed = True
                reaped.append(str(wt_path))

        if pruned_needed:
            self.runner(["git", "worktree", "prune"], cwd=self.repo_dir, timeout=15.0)
        return reaped

    def _evaluate_pr_in_isolated_worktree(
        self,
        pr_ev: PREligibilityResult,
        *,
        eval_fn: Callable[[Path], Any],
    ) -> Any:
        """Evaluate PR verification against an ephemeral detached worktree at ``headRefOid``."""
        if not pr_ev.head_sha:
            raise ValueError("missing_head_sha")
        if not (self.repo_dir / ".git").exists():
            return eval_fn(self.repo_dir)
        wt_parent = self.repo_dir / ".ops" / "autopilot" / "pr_eval_worktrees"
        wt_parent.mkdir(parents=True, exist_ok=True)
        wt_dir = Path(tempfile.mkdtemp(prefix=f"pr-{pr_ev.pr_number}-", dir=str(wt_parent)))
        try:
            shutil.rmtree(wt_dir, ignore_errors=True)
            add_proc = self.runner(
                ["git", "worktree", "add", "--detach", str(wt_dir), pr_ev.head_sha],
                cwd=self.repo_dir,
                timeout=30.0,
            )
            if add_proc.returncode != 0:
                raise RuntimeError(
                    f"pr_eval_worktree_checkout_failed:{add_proc.stderr.strip()[:200]}"
                )
            return eval_fn(wt_dir)
        finally:
            self._remove_pr_eval_worktree(wt_dir)

    def _cleanup_worktrees_for_branch(
        self,
        branch_name: str,
        *,
        max_attempts: int = 3,
        retry_delay_s: float = 0.25,
        timeout: float = WINDOWS_WORKTREE_REMOVE_TIMEOUT_S,
    ) -> list[str]:
        if not branch_name:
            return []
        proc = self.runner(["git", "worktree", "list", "--porcelain"], cwd=self.repo_dir)
        if proc.returncode != 0:
            return []
        try:
            from fractalpus.autopilot.disk_worktree_watchdog import (
                _normalize_path,
                collect_active_shift_worktree_info,
            )

            active_paths, active_branches = collect_active_shift_worktree_info(
                self.repo_dir, shifts_dir=self.shifts_dir
            )
        except Exception:
            # Fail closed: never remove worktrees when active shift ownership cannot be verified.
            return []

        norm_branch = branch_name.strip()
        if norm_branch.startswith("refs/heads/"):
            norm_branch = norm_branch[len("refs/heads/") :]
        norm_active_branches = {
            b[len("refs/heads/") :] if b.startswith("refs/heads/") else b
            for b in active_branches
        }
        if norm_branch in norm_active_branches:
            return []

        # Identify locked worktrees from porcelain output so we never touch locked shift worktrees.
        locked_paths: set[str] = {
            _normalize_path(rec_path)
            for rec_path, rec_locked in self._parse_worktree_porcelain(proc.stdout or "")
            if rec_locked
        }

        removed: list[str] = []
        attempts = max(1, int(max_attempts))
        eff_timeout = max(15.0, float(timeout))
        for wt_path in match_worktree_for_branch(proc.stdout, branch_name, repo_root=self.repo_dir):
            norm_wt = _normalize_path(wt_path)
            if norm_wt in active_paths or norm_wt in locked_paths:
                continue
            if wt_path.exists():
                status_proc = self.runner(["git", "status", "--porcelain"], cwd=wt_path)
                if status_proc.returncode != 0 or (status_proc.stdout or "").strip():
                    continue
            for attempt in range(1, attempts + 1):
                try:
                    rm_proc = self.runner(
                        ["git", "worktree", "remove", str(wt_path)],
                        cwd=self.repo_dir,
                        timeout=eff_timeout,
                    )
                except TypeError:
                    rm_proc = self.runner(
                        ["git", "worktree", "remove", str(wt_path)],
                        cwd=self.repo_dir,
                    )
                except (subprocess.TimeoutExpired, OSError):
                    rm_proc = subprocess.CompletedProcess(args=[], returncode=124, stdout="", stderr="timeout")
                if rm_proc.returncode == 0:
                    removed.append(str(wt_path))
                    break
                if attempt < attempts and retry_delay_s > 0:
                    time.sleep(min(2.0, retry_delay_s * (2 ** (attempt - 1))))
        return removed

    def _ensure_linked_issues_closed(self, body: str) -> list[int]:
        closed: list[int] = []
        for issue_num in extract_linked_issues(body):
            view_proc = self.runner(
                ["gh", "issue", "view", str(issue_num), "--json", "state"],
                cwd=self.repo_dir,
            )
            if view_proc.returncode != 0:
                continue
            try:
                state = str(json.loads(view_proc.stdout or "{}").get("state") or "").upper()
            except Exception:
                continue
            if state == "OPEN":
                close_proc = self.runner(
                    ["gh", "issue", "close", str(issue_num)],
                    cwd=self.repo_dir,
                )
                if close_proc.returncode == 0:
                    closed.append(issue_num)
        return closed

    def run_once(self) -> MergeCycleResult:
        started = time.perf_counter()
        ts = _utc_now_iso()
        result = MergeCycleResult(
            timestamp=ts,
            duration_ms=0.0,
            dry_run=self.dry_run,
            scanned_count=0,
        )

        if not self.force_merge_train:
            active_cos = detect_active_cos_agent(self.repo_dir, shifts_dir=self.shifts_dir)
            if active_cos is not None:
                cos_live, liveness_reason, liveness_details = evaluate_cos_liveness(
                    self.repo_dir,
                    active_cos,
                )
                if cos_live:
                    result.status = "yielded_to_cos"
                    result.yielded_to_cos = {**active_cos, "liveness": liveness_details}
                    result.duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
                    _append_jsonl(self.audit_log_path, {"event": "merge_train_cycle", **result.to_dict()})
                    return result
                result.escalations.append(
                    {
                        "type": "cos_stale_takeover",
                        "reason": liveness_reason,
                        "cos_conversation_id": active_cos.get("conversation_id", ""),
                        "role_key": active_cos.get("role_key", ""),
                        "liveness": liveness_details,
                    }
                )

        try:
            open_prs = self._poll_open_prs()
        except Exception as exc:
            result.errors.append(str(exc))
            result.duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
            _append_jsonl(self.audit_log_path, {"event": "merge_train_cycle", **result.to_dict()})
            return result

        result.scanned_count = len(open_prs)
        if not self.dry_run:
            open_pr_numbers = {
                int(pr["number"]) for pr in open_prs if pr.get("number") is not None
            }
            self._reap_stale_pr_eval_worktrees(open_pr_numbers=open_pr_numbers)
        forbidden_patterns = _load_repo_forbidden_patterns(self.repo_dir)

        eligible: list[PREligibilityResult] = []
        pre_verified_prs: set[int] = set()
        for pr in open_prs:
            ev = evaluate_pr_eligibility(
                pr,
                forbidden_patterns=forbidden_patterns,
                repo_dir=self.repo_dir,
                enforce_origin_gate=self.enforce_origin_gate,
            )
            if ev.eligible:
                eligible.append(ev)
                continue
            if (
                ev.reason == "merge_conflict"
                and self.enable_conflict_auto_merge
                and self.pipeline is not None
            ):
                verdict = self.pipeline.verify(ev, is_conflicting=True)
                if verdict.approved:
                    pre_verified_prs.add(ev.pr_number)
                    eligible.append(ev)
                    continue
                result.skipped_prs.append(
                    {
                        "pr_number": ev.pr_number,
                        "head_ref": ev.head_ref,
                        "reason": (
                            f"{verdict.escalation_reason}:{verdict.reason}"
                            if verdict.reason
                            else verdict.escalation_reason
                        ),
                        "blocked_stage": verdict.blocked_stage,
                    }
                )
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": ev.pr_number,
                    "head_ref": ev.head_ref,
                    "reason": verdict.escalation_reason,
                    "blocked_stage": verdict.blocked_stage,
                    "detail": verdict.reason,
                    "repair_packet": verdict.repair_packet,
                    "bon_mav_report": verdict.bon_mav_report,
                    "visual_receipt": verdict.visual_receipt,
                    "conflict_resolution": verdict.conflict_resolution,
                    "dry_run": self.dry_run,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                self._emit_comms_event(
                    to="#blocker",
                    kind="BLOCKED",
                    message=(
                        f"PR #{ev.pr_number} blocked at {verdict.blocked_stage}: "
                        f"{verdict.escalation_reason}"
                    ),
                    payload={
                        "pr_number": ev.pr_number,
                        "head_ref": ev.head_ref,
                        "blocked_stage": verdict.blocked_stage,
                        "reason": verdict.escalation_reason,
                        "detail": verdict.reason,
                        "repair_packet": verdict.repair_packet,
                    },
                )
                continue
            result.skipped_prs.append(
                {
                    "pr_number": ev.pr_number,
                    "head_ref": ev.head_ref,
                    "reason": ev.reason,
                    "violations": list(ev.violations),
                }
            )
            if ev.escalate:
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": ev.pr_number,
                    "head_ref": ev.head_ref,
                    "reason": ev.reason,
                    "violations": list(ev.violations),
                    "dry_run": self.dry_run,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)

        selected, deferred = order_disjoint_prs(eligible)
        if selected:
            from fractalpus.merge_train_cells.risk_and_tests import assess_risk

            # Record exposure for the selected batch using the CLI's repository
            # policy. Review enforcement remains opt-in on the merge train.
            _, result.high_risk_files = assess_risk(
                [path for pr_ev in selected for path in pr_ev.files],
                repo_root=self.repo_dir,
            )
        for pr_ev, overlap in deferred:
            result.skipped_prs.append(
                {
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": "disjoint_overlap_deferred",
                    "overlapping_files": overlap,
                }
            )

        base_ref, main_sha = self._resolve_main_ref_and_sha()
        sha_cache = _load_sha_verdict_cache(self.sha_cache_path)
        sha_cache_dirty = False

        for pr_ev in selected:
            # Always run local peer-review receipt/lock gate BEFORE SHA cache lookup
            # so a newly-arrived FAIL/pending review cannot be bypassed by a cached PASS.
            pr_allowed, pr_outcome, pr_reason, pr_payload = evaluate_peer_review_gate(pr_ev, self.repo_dir)
            if not pr_allowed:
                result.skipped_prs.append(
                    {
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": pr_reason,
                        "blocked_stage": "peer_review_gate",
                        "outcome": pr_outcome,
                    }
                )
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": pr_reason,
                    "blocked_stage": "peer_review_gate",
                    "outcome": pr_outcome,
                    "detail": pr_reason,
                    "peer_review": pr_payload,
                    "dry_run": self.dry_run,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                self._emit_comms_event(
                    to="#blocker",
                    kind="BLOCKED",
                    message=f"PR #{pr_ev.pr_number} blocked at peer_review_gate: {pr_reason}",
                    payload={
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "blocked_stage": "peer_review_gate",
                        "reason": pr_reason,
                        "outcome": pr_outcome,
                    },
                )
                continue

            policy_fp = self._verification_policy_fingerprint(pr_ev)
            cache_key = (
                _sha_cache_key(pr_ev.pr_number, pr_ev.head_sha, main_sha, policy_fp)
                if pr_ev.head_sha
                else ""
            )
            cached_entry = sha_cache.get(cache_key) if cache_key else None
            if (
                isinstance(cached_entry, dict)
                and cached_entry.get("verdict") == "REJECT"
                and not _is_transient_operational_failure(str(cached_entry.get("reason") or ""))
            ):
                result.skipped_prs.append(
                    {
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": f"cached_reject:{cached_entry.get('reason', 'semantic_gate_rejected')}",
                        "cache_hit": True,
                    }
                )
                continue

            cached_pass = (
                isinstance(cached_entry, dict)
                and cached_entry.get("verdict") == "PASS"
                and (self.dry_run or cached_entry.get("mode") == "live")
            )

            if pr_ev.pr_number not in pre_verified_prs and not cached_pass:
                probe_ok, probe_reason, probe_cacheable = self._probe_pr_merge_tree(base_ref, pr_ev)
                if not probe_ok:
                    if cache_key and probe_cacheable:
                        sha_cache[cache_key] = {
                            "verdict": "REJECT",
                            "reason": probe_reason,
                            "mode": "dry_run" if self.dry_run else "live",
                            "policy_fp": policy_fp,
                            "ts": ts,
                        }
                        sha_cache_dirty = True
                    result.skipped_prs.append(
                        {
                            "pr_number": pr_ev.pr_number,
                            "head_ref": pr_ev.head_ref,
                            "reason": probe_reason,
                        }
                    )
                    alert = {
                        "event": "merge_train_escalation",
                        "timestamp": ts,
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": probe_reason,
                        "dry_run": self.dry_run,
                    }
                    result.escalations.append(alert)
                    _append_jsonl(self.escalations_log_path, alert)
                    continue

                if self.pipeline is not None:
                    try:
                        verdict = self._evaluate_pr_in_isolated_worktree(
                            pr_ev,
                            eval_fn=lambda eval_root: self.pipeline.verify(pr_ev, eval_repo_dir=eval_root),  # type: ignore[union-attr]
                        )
                    except Exception as exc:
                        # Operational/checkout exceptions are transient — never poison the SHA cache.
                        err_reason = f"{type(exc).__name__}: {exc}"
                        result.skipped_prs.append(
                            {
                                "pr_number": pr_ev.pr_number,
                                "head_ref": pr_ev.head_ref,
                                "reason": err_reason,
                            }
                        )
                        continue
                    if not verdict.approved:
                        rej_reason = verdict.reason or verdict.escalation_reason
                        if cache_key and not _is_transient_operational_failure(rej_reason):
                            sha_cache[cache_key] = {
                                "verdict": "REJECT",
                                "reason": rej_reason,
                                "mode": "dry_run" if self.dry_run else "live",
                                "policy_fp": policy_fp,
                                "ts": ts,
                            }
                            sha_cache_dirty = True
                        result.skipped_prs.append(
                            {
                                "pr_number": pr_ev.pr_number,
                                "head_ref": pr_ev.head_ref,
                                "reason": (
                                    f"{verdict.escalation_reason}:{verdict.reason}"
                                    if verdict.reason
                                    else verdict.escalation_reason
                                ),
                                "blocked_stage": verdict.blocked_stage,
                            }
                        )
                        alert = {
                            "event": "merge_train_escalation",
                            "timestamp": ts,
                            "pr_number": pr_ev.pr_number,
                            "head_ref": pr_ev.head_ref,
                            "reason": verdict.escalation_reason,
                            "blocked_stage": verdict.blocked_stage,
                            "detail": verdict.reason,
                            "repair_packet": verdict.repair_packet,
                            "bon_mav_report": verdict.bon_mav_report,
                            "visual_receipt": verdict.visual_receipt,
                            "dry_run": self.dry_run,
                        }
                        result.escalations.append(alert)
                        _append_jsonl(self.escalations_log_path, alert)
                        self._emit_comms_event(
                            to="#blocker",
                            kind="BLOCKED",
                            message=(
                                f"PR #{pr_ev.pr_number} blocked at {verdict.blocked_stage}: "
                                f"{verdict.escalation_reason}"
                            ),
                            payload={
                                "pr_number": pr_ev.pr_number,
                                "head_ref": pr_ev.head_ref,
                                "blocked_stage": verdict.blocked_stage,
                                "reason": verdict.escalation_reason,
                                "detail": verdict.reason,
                                "repair_packet": verdict.repair_packet,
                            },
                        )
                        continue
                    if cache_key:
                        sha_cache[cache_key] = {
                            "verdict": "PASS",
                            "reason": "approved",
                            "mode": "dry_run" if self.dry_run else "live",
                            "policy_fp": policy_fp,
                            "ts": ts,
                        }
                        sha_cache_dirty = True
                else:
                    ci_sha = pr_ev.head_sha if (pr_ev.ci_invariants_verified and pr_ev.head_sha) else None
                    allow_gpu_eval = load_allow_gpu_in_eval_worktrees(self.repo_dir)
                    transient_exc = False
                    try:
                        gate_ok, gate_reason = self._evaluate_pr_in_isolated_worktree(
                            pr_ev,
                            eval_fn=lambda eval_root: _run_optional_semantic_gate(
                                pr_ev,
                                eval_root,
                                ci_verified_head_sha=ci_sha,
                                allow_gpu_in_eval_worktrees=allow_gpu_eval,
                            ),
                        )
                    except Exception as exc:
                        gate_ok, gate_reason = False, f"{type(exc).__name__}: {exc}"
                        transient_exc = True
                    if not gate_ok:
                        if (
                            cache_key
                            and not transient_exc
                            and not _is_transient_operational_failure(gate_reason)
                        ):
                            sha_cache[cache_key] = {
                                "verdict": "REJECT",
                                "reason": gate_reason or "semantic_gate_rejected",
                                "mode": "dry_run" if self.dry_run else "live",
                                "policy_fp": policy_fp,
                                "ts": ts,
                            }
                            sha_cache_dirty = True
                        result.skipped_prs.append(
                            {
                                "pr_number": pr_ev.pr_number,
                                "head_ref": pr_ev.head_ref,
                                "reason": (
                                    f"semantic_gate_rejected:{gate_reason}"
                                    if gate_reason
                                    else "semantic_gate_rejected"
                                ),
                            }
                        )
                        alert = {
                            "event": "merge_train_escalation",
                            "timestamp": ts,
                            "pr_number": pr_ev.pr_number,
                            "head_ref": pr_ev.head_ref,
                            "reason": "semantic_gate_rejected",
                            "detail": gate_reason,
                            "dry_run": self.dry_run,
                        }
                        result.escalations.append(alert)
                        _append_jsonl(self.escalations_log_path, alert)
                        self._emit_comms_event(
                            to="#blocker",
                            kind="BLOCKED",
                            message=f"PR #{pr_ev.pr_number} blocked at phase4_semantic_gate: semantic_gate_rejected",
                            payload={
                                "pr_number": pr_ev.pr_number,
                                "head_ref": pr_ev.head_ref,
                                "blocked_stage": "phase4_semantic_gate",
                                "reason": "semantic_gate_rejected",
                                "detail": gate_reason,
                            },
                        )
                        continue
                    if cache_key:
                        sha_cache[cache_key] = {
                            "verdict": "PASS",
                            "reason": "approved",
                            "mode": "dry_run" if self.dry_run else "live",
                            "policy_fp": policy_fp,
                            "ts": ts,
                        }
                        sha_cache_dirty = True

            if self.dry_run:
                result.planned_prs.append(pr_ev.pr_number)
                continue

            try:
                fresh_pr = self._refresh_pr_for_merge(pr_ev.pr_number)
            except Exception as exc:
                err_msg = f"pre-merge refresh for PR #{pr_ev.pr_number} failed: {exc}"
                result.errors.append(err_msg)
                result.skipped_prs.append(
                    {
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": "pre_merge_refresh_failed",
                    }
                )
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": "pre_merge_refresh_failed",
                    "detail": err_msg,
                    "dry_run": False,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                continue

            fresh_ev = evaluate_pr_eligibility(
                fresh_pr,
                forbidden_patterns=forbidden_patterns,
                repo_dir=self.repo_dir,
                enforce_origin_gate=self.enforce_origin_gate,
            )
            if not fresh_ev.eligible:
                skip_reason = f"pre_merge_recheck_failed:{fresh_ev.reason}"
                result.skipped_prs.append(
                    {
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": skip_reason,
                    }
                )
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": skip_reason,
                    "detail": fresh_ev.reason,
                    "dry_run": False,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                continue

            if not fresh_ev.head_sha:
                result.skipped_prs.append(
                    {
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": "missing_head_sha",
                    }
                )
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": "missing_head_sha",
                    "detail": "pre-merge refresh returned empty head_sha",
                    "dry_run": False,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                continue

            if fresh_ev.head_sha != pr_ev.head_sha:
                result.skipped_prs.append(
                    {
                        "pr_number": pr_ev.pr_number,
                        "head_ref": pr_ev.head_ref,
                        "reason": "head_changed_since_poll",
                    }
                )
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": "head_changed_since_poll",
                    "detail": f"expected={pr_ev.head_sha} actual={fresh_ev.head_sha}",
                    "dry_run": False,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                continue

            verified_head_sha = fresh_ev.head_sha

            def _do_merge(cp: Any, _pr_ev: Any = pr_ev, _sha: str = verified_head_sha) -> tuple[bool, str, str]:
                merge_cmd = [
                    "gh",
                    "pr",
                    "merge",
                    str(_pr_ev.pr_number),
                    "--squash",
                    "--delete-branch",
                    "--match-head-commit",
                    _sha,
                ]
                merge_proc = self.runner(merge_cmd, cwd=self.repo_dir)
                if merge_proc.returncode != 0:
                    return (
                        False,
                        "",
                        f"gh pr merge #{_pr_ev.pr_number} failed: {merge_proc.stderr.strip()}",
                    )
                return True, _extract_merge_sha(merge_proc.stdout), ""

            def _do_cleanup(cp: Any, _head_ref: str = pr_ev.head_ref) -> list[str]:
                return self._cleanup_worktrees_for_branch(_head_ref)

            hooks = ReconcileStepHooks(
                merge_fn=_do_merge,
                cleanup_worktrees_fn=_do_cleanup,
            )
            rec_result = reconcile_pr(
                self.reconcile_store,
                pr_ev.pr_number,
                pr_ev.head_ref,
                verified_head_sha,
                hooks,
            )
            if rec_result.duplicate_skipped:
                continue
            if not rec_result.merged:
                err_msg = rec_result.error or f"gh pr merge #{pr_ev.pr_number} failed"
                result.errors.append(err_msg)
                alert = {
                    "event": "merge_train_escalation",
                    "timestamp": ts,
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "reason": "merge_command_failed",
                    "detail": err_msg,
                    "dry_run": False,
                }
                result.escalations.append(alert)
                _append_jsonl(self.escalations_log_path, alert)
                continue

            result.merged_prs.append(pr_ev.pr_number)
            merge_sha = rec_result.merge_sha

            pull_proc = self.runner(["git", "pull", "--ff-only", "origin", "main"], cwd=self.repo_dir)
            if pull_proc.returncode != 0:
                result.errors.append(f"git pull --ff-only origin main failed: {pull_proc.stderr.strip()}")

            removed_wts = rec_result.worktrees_removed
            result.worktrees_removed.extend(removed_wts)
            closed_issues = self._ensure_linked_issues_closed(pr_ev.body)
            result.issues_closed.extend(closed_issues)

            linked_issues = extract_linked_issues(pr_ev.body)
            _record_merkle_pr_merge(
                self.repo_dir,
                pr_number=pr_ev.pr_number,
                merge_sha=merge_sha,
                branch=pr_ev.head_ref,
                issue_number=linked_issues[0] if linked_issues else None,
                metadata={
                    "files_count": len(pr_ev.files),
                    "issues_closed": closed_issues,
                    "worktrees_removed_count": len(removed_wts),
                },
            )
            self._emit_comms_event(
                to="@l0",
                kind="MERGED",
                message=f"Merged PR #{pr_ev.pr_number} ({pr_ev.head_ref})",
                payload={
                    "pr_number": pr_ev.pr_number,
                    "head_ref": pr_ev.head_ref,
                    "merge_sha": merge_sha,
                    "issues_closed": closed_issues,
                },
            )

        if sha_cache_dirty:
            try:
                _save_sha_verdict_cache(self.sha_cache_path, sha_cache)
            except OSError:
                pass
        result.duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
        _append_jsonl(self.audit_log_path, {"event": "merge_train_cycle", **result.to_dict()})
        return result

    def run_daemon(self, *, max_cycles: int | None = None) -> list[MergeCycleResult]:
        cycles: list[MergeCycleResult] = []
        count = 0
        try:
            while max_cycles is None or count < max_cycles:
                t0 = time.perf_counter()
                cycles.append(self.run_once())
                count += 1
                if max_cycles is not None and count >= max_cycles:
                    break
                elapsed = time.perf_counter() - t0
                sleep_s = max(0.0, self.interval_seconds - elapsed)
                if sleep_s > 0:
                    time.sleep(sleep_s)
        except KeyboardInterrupt:
            pass
        return cycles


@dataclass
class BranchCutReleaseResult:
    """Structured receipt for a Never-Freeze release/vX.Y.Z branch-cut."""

    timestamp: str
    version_tag: str
    bare_version: str
    branch_name: str
    worktree_path: str
    base_ref: str
    dry_run: bool
    pushed: bool = False
    tag_created: bool = False
    backport_pr_url: str = ""
    steps: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class NeverFreezeBranchCutRelease:
    """Cut an isolated release/vX.Y.Z worktree & branch without freezing main."""

    def __init__(
        self,
        repo_dir: Path | str | None = None,
        *,
        audit_log_path: Path | None = None,
        runner: CommandRunner | None = None,
    ) -> None:
        self.repo_dir = Path(repo_dir).resolve() if repo_dir is not None else Path.cwd().resolve()
        self.audit_log_path = audit_log_path or (self.repo_dir / ".ops" / "autopilot" / "merge_train_v2.jsonl")
        self.runner: CommandRunner = runner or _default_runner

    def _resolve_base_ref(self) -> str:
        proc = self.runner(["git", "rev-parse", "--verify", "origin/main"], cwd=self.repo_dir)
        if proc.returncode == 0:
            return "origin/main"
        return "main"

    def execute(
        self,
        version: str,
        *,
        dry_run: bool = False,
        push: bool = True,
        open_backport_pr: bool = False,
        worktree_base: Path | str | None = None,
    ) -> BranchCutReleaseResult:
        tag, bare = normalize_release_version(version)
        branch_name = f"release/{tag}"
        base_dir = (
            Path(worktree_base).resolve()
            if worktree_base is not None
            else (self.repo_dir.parent / ".release-worktrees").resolve()
        )
        wt_path = base_dir / f"release-{tag}"
        base_ref = self._resolve_base_ref()

        result = BranchCutReleaseResult(
            timestamp=_utc_now_iso(),
            version_tag=tag,
            bare_version=bare,
            branch_name=branch_name,
            worktree_path=str(wt_path),
            base_ref=base_ref,
            dry_run=dry_run,
        )

        planned_steps = [
            {"step": "worktree_add", "cmd": ["git", "worktree", "add", "-b", branch_name, str(wt_path), base_ref]},
            {"step": "sync_living_docs", "cmd": [sys.executable, "scripts/sync_living_docs.py"]},
            {"step": "check_release_parity", "cmd": [sys.executable, "scripts/check_release_parity.py", "--dry-run"]},
            {"step": "check_public_hygiene", "cmd": [sys.executable, "scripts/check_public_hygiene.py"]},
            {"step": "commit_release", "cmd": ["git", "commit", "-m", f"chore(release): cut {tag}"]},
            {"step": "tag_release", "cmd": ["git", "tag", "-a", tag, "-m", f"Release {tag}"]},
        ]
        if push:
            planned_steps.append({"step": "push_release", "cmd": ["git", "push", "origin", branch_name, tag]})
        if open_backport_pr:
            planned_steps.append(
                {
                    "step": "backport_pr",
                    "cmd": [
                        "gh",
                        "pr",
                        "create",
                        "--base",
                        "main",
                        "--head",
                        branch_name,
                        "--title",
                        f"chore(release): backport {tag} changelog & version files",
                        "--body",
                        f"Automated never-freeze backport from `{branch_name}`.",
                    ],
                }
            )

        if dry_run:
            result.steps = [{**s, "status": "planned"} for s in planned_steps]
            _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
            return result

        wt_path.parent.mkdir(parents=True, exist_ok=True)
        add_proc = self.runner(
            ["git", "worktree", "add", "-b", branch_name, str(wt_path), base_ref],
            cwd=self.repo_dir,
        )
        result.steps.append({"step": "worktree_add", "returncode": add_proc.returncode})
        if add_proc.returncode != 0:
            result.errors.append(f"git worktree add failed: {add_proc.stderr.strip()}")
            _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
            return result

        # Run optional release-prep scripts inside the isolated worktree (never touching main)
        for step_name, rel_script, extra_args in (
            ("sync_living_docs", "scripts/sync_living_docs.py", []),
            ("check_release_parity", "scripts/check_release_parity.py", ["--dry-run"]),
            ("check_public_hygiene", "scripts/check_public_hygiene.py", []),
        ):
            script_path = wt_path / rel_script
            if not script_path.is_file():
                result.steps.append({"step": step_name, "status": "skipped_missing"})
                continue
            proc = self.runner([sys.executable, str(script_path), *extra_args], cwd=wt_path)
            result.steps.append({"step": step_name, "returncode": proc.returncode})
            if proc.returncode != 0:
                result.errors.append(f"{step_name} failed ({proc.returncode}): {proc.stderr.strip()}")
                _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
                return result

        # Stage and commit any generated release changes on release/vX.Y.Z
        status_proc = self.runner(["git", "status", "--porcelain"], cwd=wt_path)
        if status_proc.returncode == 0 and status_proc.stdout.strip():
            self.runner(["git", "add", "-A"], cwd=wt_path)
            commit_proc = self.runner(
                ["git", "commit", "-m", f"chore(release): cut {tag}"],
                cwd=wt_path,
            )
            result.steps.append({"step": "commit_release", "returncode": commit_proc.returncode})
            if commit_proc.returncode != 0:
                result.errors.append(f"git commit failed: {commit_proc.stderr.strip()}")
                _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
                return result
        else:
            result.steps.append({"step": "commit_release", "status": "clean_no_changes"})

        tag_proc = self.runner(
            ["git", "tag", "-a", tag, "-m", f"Release {tag}"],
            cwd=wt_path,
        )
        result.steps.append({"step": "tag_release", "returncode": tag_proc.returncode})
        if tag_proc.returncode != 0:
            result.errors.append(f"git tag failed: {tag_proc.stderr.strip()}")
            _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
            return result
        result.tag_created = True

        if push:
            push_proc = self.runner(
                ["git", "push", "origin", branch_name, tag],
                cwd=wt_path,
            )
            result.steps.append({"step": "push_release", "returncode": push_proc.returncode})
            if push_proc.returncode != 0:
                result.errors.append(f"git push failed: {push_proc.stderr.strip()}")
                _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
                return result
            result.pushed = True

        if open_backport_pr:
            pr_proc = self.runner(
                [
                    "gh",
                    "pr",
                    "create",
                    "--base",
                    "main",
                    "--head",
                    branch_name,
                    "--title",
                    f"chore(release): backport {tag} changelog & version files",
                    "--body",
                    f"Automated never-freeze backport from `{branch_name}`.",
                ],
                cwd=wt_path,
            )
            result.steps.append({"step": "backport_pr", "returncode": pr_proc.returncode})
            if pr_proc.returncode == 0:
                result.backport_pr_url = pr_proc.stdout.strip()
            else:
                result.errors.append(f"gh pr create failed: {pr_proc.stderr.strip()}")

        if result.tag_created:
            _record_merkle_custom(
                self.repo_dir,
                actor="autopilot.release_cut",
                payload={
                    "event": "branch_cut_release",
                    "version_tag": tag,
                    "branch_name": branch_name,
                    "pushed": result.pushed,
                },
            )

        _append_jsonl(self.audit_log_path, {"event": "branch_cut_release", **result.to_dict()})
        return result
